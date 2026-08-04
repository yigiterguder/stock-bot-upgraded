"""Cross-process broker-operation guard: identity, OS lock, order intent.

P0 Phase 1. These three concerns live in one module because they are only ever
used together, at exactly one place: the centralized order-submission boundary.

  order intent      RISK_INCREASING_ENTRY / PROTECTIVE_ORDER / RISK_REDUCING_EXIT
                    / EMERGENCY_FLATTEN / UNKNOWN. Unrecognized or omitted intent
                    normalizes to UNKNOWN, which is BLOCKED - omitting the intent
                    can never permit a submission.
  broker identity   the stable account id the BROKER returns, plus environment
                    (paper/live) and deployment. Never derived from credentials,
                    API-key prefixes, filenames, config labels, or PIDs.
                    Unreadable identity => risk-increasing operations fail closed.
  broker lock       an OS-level exclusive lock scoped to (account, environment),
                    so stock_bot_1h and stock_bot_daily operating on the same
                    account and environment contend for the SAME lock.

Why the lock exists: an orchestration-level latch check is not sufficient,
because ~290 lines of broker I/O run between that check and the actual submit.
A concurrent process can engage the latch inside that window. The authoritative
check therefore happens INSIDE the critical section, immediately before the
submit, on a latch re-read from disk (see authorized_submit).

Lock implementation: Windows msvcrt.locking (production) and POSIX fcntl.flock
(CI seam). Both are held by the kernel against an open handle, so an abruptly
killed process releases the lock automatically - there is no PID file and no
stale-lock cleanup step.

Runtime state (lock files, latch) lives OUTSIDE the repository and is resolved
from the environment / user profile, never from the current working directory.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import time


# ---- order intent --------------------------------------------------------
RISK_INCREASING_ENTRY = "RISK_INCREASING_ENTRY"
PROTECTIVE_ORDER = "PROTECTIVE_ORDER"
RISK_REDUCING_EXIT = "RISK_REDUCING_EXIT"
EMERGENCY_FLATTEN = "EMERGENCY_FLATTEN"
UNKNOWN = "UNKNOWN"

KNOWN_INTENTS = frozenset({
    RISK_INCREASING_ENTRY, PROTECTIVE_ORDER, RISK_REDUCING_EXIT,
    EMERGENCY_FLATTEN, UNKNOWN,
})
# Intents an engaged / corrupt / foreign / unverifiable latch must block.
LATCH_BLOCKED_INTENTS = frozenset({RISK_INCREASING_ENTRY, UNKNOWN})


# Per-process re-entrancy depth per lock file (see broker_lock).
_HELD_DEPTH: dict = {}


class OrderBlocked(RuntimeError):
    """A submission was refused by the safety boundary. Never a broker error."""


class LockUnavailable(RuntimeError):
    """The account-scoped lock could not be acquired within the timeout."""


class IdentityUnavailable(RuntimeError):
    """Broker account identity could not be read or verified."""


def normalize_intent(intent):
    """Map anything unrecognized (including None) to UNKNOWN, which is blocked."""
    return intent if intent in KNOWN_INTENTS else UNKNOWN


# ---- runtime state directory (outside the repo, cwd-independent) ---------
def state_dir():
    """Absolute runtime-state directory. Never relative to the cwd.

    Override with STOCK_BOT_STATE_DIR. Default: %LOCALAPPDATA%\\stock-bot on
    Windows, $XDG_STATE_HOME/stock-bot (or ~/.local/state/stock-bot) elsewhere.
    """
    base = os.environ.get("STOCK_BOT_STATE_DIR")
    if not base:
        if os.name == "nt":
            root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        else:
            root = os.environ.get("XDG_STATE_HOME") or os.path.join(
                os.path.expanduser("~"), ".local", "state"
            )
        base = os.path.join(root, "stock-bot")
    return os.path.abspath(os.path.expanduser(base))


# ---- broker identity -----------------------------------------------------
def _default_account_reader():
    import stock_bot_1h as _b
    return _b.get_trading_client().get_account()


def _default_environment():
    import stock_bot_1h as _b
    return "paper" if getattr(_b, "ALPACA_PAPER", True) else "live"


def _default_deployment():
    import bot_config
    return str(getattr(bot_config, "STRATEGY_VERSION", "UNKNOWN"))


def resolve_identity(*, account_reader=None, environment=None, deployment=None):
    """Return {'account_id','environment','deployment','fingerprint'}.

    ``fingerprint`` = sha256(account_id|environment)[:16]. Deployment is
    deliberately NOT in the fingerprint: the hourly and daily bots must resolve
    to the SAME lock and the SAME latch identity on one account+environment.
    The raw account number therefore never appears in a lock filename.

    Raises IdentityUnavailable when the broker cannot be read or returns no
    stable id - callers must fail closed for risk-increasing intents.
    """
    try:
        acct = (account_reader or _default_account_reader)()
    except Exception as e:
        raise IdentityUnavailable(f"broker account unreadable: {type(e).__name__}:{e}")

    account_id = str(
        getattr(acct, "account_number", "") or getattr(acct, "id", "") or ""
    ).strip()
    if not account_id:
        raise IdentityUnavailable("broker returned no stable account identifier")

    env = str(environment if environment is not None else _default_environment())
    dep = str(deployment if deployment is not None else _default_deployment())
    fingerprint = hashlib.sha256(f"{account_id}|{env}".encode("utf-8")).hexdigest()[:16]
    return {
        "account_id": account_id,
        "environment": env,
        "deployment": dep,
        "fingerprint": fingerprint,
    }


# ---- OS-level cross-process lock -----------------------------------------
# ---- LOCK ACQUISITION ORDER (the ONLY permitted order) -------------------
#   1. the ENVIRONMENT-WIDE mutation lock   env_lock_path(environment)
#   2. the account lock, if identity known  lock_path(fingerprint)
#
# Every broker-mutating path takes the environment lock FIRST and holds it
# through reconciliation, authorization, the broker submission, and the local
# state transition. No path may take the account lock first. That fixed order is
# what makes the hierarchy deadlock-free, and it is what makes identified and
# unidentified mutations contend: an operation whose account identity could not
# be resolved still holds the same environment lock as an identified one, so the
# two can never enter disjoint critical sections.
LOCK_ORDER = ("environment", "account")


def lock_path(fingerprint):
    """Lock file for one (account, environment). Fingerprint only - no raw id."""
    return os.path.join(state_dir(), f"broker-{fingerprint}.lock")


def env_lock_path(environment):
    """Environment-wide broker-mutation lock: every mutation contends here."""
    safe = "".join(c for c in str(environment or "unknown") if c.isalnum() or c in "-_")
    return os.path.join(state_dir(), f"broker-env-{safe or 'unknown'}.lock")


def _os_lock(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _os_unlock(handle):
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def mutation_lock(environment, fingerprint=None, *, timeout=10.0,
                  env_path=None, account_path=None):
    """Acquire the broker-mutation locks in the ONE permitted order.

    environment lock first (always), then the account lock when identity is
    known. See LOCK_ORDER. Both are held for the whole body.
    """
    with broker_lock(f"env-{environment}", timeout=timeout,
                     path=env_path or env_lock_path(environment)):
        if fingerprint is None:
            yield ("environment",)
        else:
            with broker_lock(fingerprint, timeout=timeout, path=account_path):
                yield ("environment", "account")


@contextlib.contextmanager
def broker_lock(fingerprint, *, timeout=10.0, poll_seconds=0.02, path=None):
    """Exclusive OS lock for one (account, environment). Bounded + deterministic.

    Raises LockUnavailable if it cannot be acquired within ``timeout``. The
    caller must treat that as a failure, never as a verified outcome.
    """
    target = path or lock_path(fingerprint)

    # Re-entrant within one process. The OS lock is per-handle, so taking the
    # same region twice from one process would fail; but a path that already
    # holds the lock is, by definition, already serialized against every other
    # process. This is what lets an outer reconciliation hold the lock while an
    # inner order primitive re-declares the same critical section.
    depth = _HELD_DEPTH.get(target, 0)
    if depth:
        _HELD_DEPTH[target] = depth + 1
        try:
            yield target
        finally:
            _HELD_DEPTH[target] -= 1
        return

    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    handle = open(target, "a+b")
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        while True:
            try:
                _os_lock(handle)
                break
            except OSError as e:
                if time.monotonic() >= deadline:
                    raise LockUnavailable(
                        f"broker lock busy after {timeout}s: {target} ({e})"
                    )
                time.sleep(poll_seconds)
        _HELD_DEPTH[target] = 1
        try:
            yield target
        finally:
            _HELD_DEPTH.pop(target, None)
            _os_unlock(handle)
    finally:
        handle.close()


# ---- the authoritative submission boundary -------------------------------
def authorized_submit(intent, description, submit, *, identity=None,
                      latch_path=None, lock_timeout=10.0, lock_path_override=None,
                      account_reader=None, environment=None, reconcile=None,
                      on_success=None):
    """Run ``submit()`` inside the broker-mutation critical section.

    UNKNOWN is refused immediately and unconditionally (no declared intent).

    Order, for every mutating intent:
      1. resolve identity (MANDATORY for RISK_INCREASING_ENTRY),
      2. acquire the ENVIRONMENT lock, then the account lock (see LOCK_ORDER),
      3. re-read the latch FROM DISK (RISK_INCREASING_ENTRY only),
      4. run ``reconcile()`` - the authoritative in-lock duplicate check,
      5. submit AT MOST ONCE, still holding both locks,
      6. run ``on_success(result)`` to persist the state transition, still
         holding both locks,
      7. release deterministically.

    ``reconcile`` is what actually prevents duplicates. Serialization alone does
    not: two processes can take the lock one after the other and each submit.
    If ``reconcile()`` returns anything other than None, that value is returned
    and ``submit`` is NEVER called.

    PROTECTIVE_ORDER / RISK_REDUCING_EXIT / EMERGENCY_FLATTEN are never
    latch-blocked, but take the same environment lock as entries.
    """
    from execution import safety_latch

    intent = normalize_intent(intent)

    # UNKNOWN is refused outright, not merely when a latch happens to be
    # engaged: an order whose intent was never declared cannot be reasoned
    # about, so omitting the intent must never permit a submission.
    if intent == UNKNOWN:
        raise OrderBlocked(
            f"{description} BLOCKED [UNKNOWN]: order intent was not declared; "
            f"classify it as one of {sorted(KNOWN_INTENTS - {UNKNOWN})}"
        )

    latch_applies = intent in LATCH_BLOCKED_INTENTS

    # Identity is MANDATORY for a latch-applicable intent, so it is resolved
    # here when the caller did not supply it. For protective / exit intents we
    # only resolve when the caller handed us a reader: those paths must not add
    # a broker round-trip to an emergency exit, and a caller that injected a
    # broker (tests, fakes) must never fall through to the real account API.
    if identity is None and (latch_applies or account_reader is not None):
        try:
            identity = resolve_identity(account_reader=account_reader)
        except IdentityUnavailable as e:
            if latch_applies:
                raise OrderBlocked(
                    f"{description} BLOCKED [{intent}]: broker identity "
                    f"unverifiable ({e})"
                )
            # Protective/exit work must not stop because identity is unreadable;
            # it still serializes on a shared fallback namespace.
            identity = None

    # The environment is resolvable locally (config), never via the broker, so an
    # identity-unresolved protective/emergency op still contends on the same
    # environment lock as an identified one.
    if environment is None:
        environment = (identity or {}).get("environment") or _safe_environment()
    fingerprint = identity["fingerprint"] if identity else None

    with mutation_lock(environment, fingerprint, timeout=lock_timeout,
                       account_path=lock_path_override):
        if latch_applies:
            verdict = safety_latch.entry_verdict(identity, path=latch_path)
            if verdict is not None:
                raise OrderBlocked(f"{description} BLOCKED [{intent}]: {verdict}")

        if reconcile is not None:
            already = reconcile()
            if already is not None:
                # An equivalent operation is already done or in flight. This is
                # an idempotent non-submission, not a failure.
                return already

        result = submit()

        if on_success is not None:
            on_success(result)
        return result


def _safe_environment():
    try:
        return _default_environment()
    except Exception:
        return "unknown"
