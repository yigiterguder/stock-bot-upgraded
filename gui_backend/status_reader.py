"""READ-ONLY configuration + safety/runtime status for the desktop GUI.

Nothing in this module writes anything. It reads the same config seam the bot
reads (``bot_config``) and the same durable safety state the engine owns
(safety latch, entry-generation barrier), and it renders a summary of the most
recent run.

Fail-closed presentation rules:
  * an unreadable value is reported as UNKNOWN / FAILED, never as safe,
  * a failed broker query is NEVER rendered as "0 positions" or "none",
  * credentials are never read into any returned structure.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from gui_backend.process_manager import SECRET_ENV_KEYS, redact


UNKNOWN = "UNKNOWN"

# ---- run classification --------------------------------------------------
# A subprocess exit code of 0 means ONLY that the interpreter exited normally.
# It says nothing about whether the trading run could see the broker. These
# semantic verdicts therefore OVERRIDE exit_code == 0.
STATUS_OK = "OK"
STATUS_RUNNING = "RUNNING"
STATUS_STOPPED = "STOPPED"
STATUS_FAILED = "FAILED"
STATUS_FAILED_BROKER_AUTH = "FAILED_BROKER_AUTH"
STATUS_FAILED_BROKER_STATE_UNKNOWN = "FAILED_BROKER_STATE_UNKNOWN"
# Preflight verified the broker from the SAME environment the child received,
# yet the child still reported an auth failure. That is a mismatch between the
# supervisor's view and the child's, not a generic unknown - and never OK.
STATUS_CHILD_BROKER_AUTH_MISMATCH = "CHILD_BROKER_AUTH_MISMATCH"
# No run has happened yet. NOT a failure - there is simply nothing to judge.
# Previously this rendered as FAILED_BROKER_STATE_UNKNOWN, which looked like a
# failed run on a panel that had never launched anything.
STATUS_NO_RUN = "NO_RUN"
# A run happened and produced no broker EVIDENCE either way: no failure was
# reported, but the end-of-run position/order summary was never observed. Never
# OK (we cannot confirm success), but not a proven broker failure either.
STATUS_INCOMPLETE_SUMMARY = "INCOMPLETE_SUMMARY"

FAILURE_STATUSES = frozenset({
    STATUS_FAILED, STATUS_FAILED_BROKER_AUTH, STATUS_FAILED_BROKER_STATE_UNKNOWN,
    STATUS_CHILD_BROKER_AUTH_MISMATCH,
})

# Statuses that are NOT proven failures but are also NOT success. The Run
# Summary must never paint these green.
UNVERIFIED_STATUSES = frozenset({STATUS_NO_RUN, STATUS_INCOMPLETE_SUMMARY})

# Keys whose presence proves a run record describes a real run.
RUN_IDENTITY_KEYS = ("started_at", "ended_at", "pid", "exit_code", "label",
                     "argv", "status")

# ---- configuration read status -------------------------------------------
# read_config() returns the SAME schema on every path. This says whether the
# values in it are trustworthy; a failure is never presented as a valid empty
# configuration.
CONFIG_OK = "OK"
CONFIG_PARTIAL = "PARTIAL"
CONFIG_UNREADABLE = "UNREADABLE"


def empty_symbols():
    """The symbol schema. Identical on the success and the failure path."""
    return {"trade": [], "watch": [], "disabled": []}

# Substrings that prove the broker rejected us. Matched case-insensitively.
AUTH_FAILURE_MARKERS = (
    "unauthorized", "401", "authorization required", "authentication failed",
    "invalid api key", "forbidden", "access key verification failed",
)
# Substrings that prove a broker read did not complete.
BROKER_FAILURE_MARKERS = (
    "get_account failed", "get_all_positions failed", "get_orders failed",
    "list_positions failed", "equity retrieval", "account retrieval",
)


class StatusReader:
    """Read-only view of configuration, safety state and the last run."""

    def __init__(self, project_root, config_module=None, latch_module=None,
                 barrier_module=None, runtime_module=None):
        self.project_root = Path(project_root).resolve()
        self._config_module = config_module
        self._latch_module = latch_module
        self._barrier_module = barrier_module
        self._runtime_module = runtime_module
        self._runtime_failed = False

    # ---- lazy seams (injectable for tests) ----
    def _config(self):
        if self._config_module is not None:
            return self._config_module
        import bot_config
        return bot_config

    def _latch(self):
        if self._latch_module is not None:
            return self._latch_module
        from execution import safety_latch
        return safety_latch

    def _barrier(self):
        if self._barrier_module is not None:
            return self._barrier_module
        from state import entry_barrier
        return entry_barrier

    def _runtime_value(self, name):
        """Read-only lookup of a runtime constant on the hourly bot module.

        Only consulted when bot_config does not define the name. Never imports
        or reads the daily-timeframe variant, and never writes anything.
        """
        if self._runtime_failed:
            return None
        module = self._runtime_module
        if module is None:
            try:
                import stock_bot_1h as module
            except Exception:
                self._runtime_failed = True
                return None
            self._runtime_module = module
        try:
            value = getattr(module, name, None)
        except Exception:
            return None
        return value

    # ---- configuration (read-only) ----
    def read_config(self):
        """Configuration panel payload. Never mutates anything.

        The returned schema is IDENTICAL on every path - success, partial read
        and total failure - so the frontend can never be handed a shape it does
        not expect. ``symbols`` is always the {trade, watch, disabled} mapping,
        never a bare list. ``status`` says whether the values are trustworthy:
        a failed read is reported as UNREADABLE, never as a valid empty
        configuration.
        """
        try:
            cfg = self._config()
        except Exception as e:
            return {
                "ok": False,
                "status": CONFIG_UNREADABLE,
                "error": f"{type(e).__name__}: {e}",
                "error_type": type(e).__name__,
                "trading_mode": UNKNOWN, "go_live": UNKNOWN,
                "b_tier_enabled": UNKNOWN, "risk_per_trade": UNKNOWN,
                "max_portfolio_slots": UNKNOWN,
                "symbols": empty_symbols(),
                "symbols_verified": False,
                "data_source": UNKNOWN, "pending_age_limit_hours": UNKNOWN,
                "strategy_version": UNKNOWN,
            }

        errors = []

        def _get(name, default=UNKNOWN):
            # A config module that RAISES on attribute access must degrade to
            # UNKNOWN, never to a value that reads as safe.
            try:
                value = getattr(cfg, name, default)
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}")
                return default
            if value is None or value is default:
                # A few runtime constants (MAX_OPEN_PLUS_PENDING, DATA_SOURCE)
                # live on stock_bot_1h rather than bot_config. Read-only
                # fallback; the daily bot is never consulted.
                fallback = self._runtime_value(name)
                if fallback is not None:
                    return fallback
            return default if value is None else value

        symbols = {
            "trade": list(_get("TRADE_SYMBOLS", []) or []),
            "watch": list(_get("WATCH_SYMBOLS", []) or []),
            "disabled": list(_get("DISABLED_SYMBOLS", []) or []),
        }
        return {
            "ok": not errors,
            "status": CONFIG_OK if not errors else CONFIG_PARTIAL,
            "error": ("; ".join(errors) if errors else None),
            "error_type": None if not errors else "AttributeReadFailed",
            "trading_mode": _get("TRADING_MODE"),
            "go_live": _get("GO_LIVE"),
            "b_tier_enabled": _get("B_TIER_TRADE_ENABLED"),
            "risk_per_trade": _get("RISK_PER_TRADE"),
            "max_portfolio_slots": _get("MAX_OPEN_PLUS_PENDING"),
            "symbols": symbols,
            "symbols_verified": not errors,
            "data_source": _get("DATA_SOURCE"),
            "pending_age_limit_hours": _get("MAX_PENDING_AGE_HOURS"),
            "strategy_version": _get("STRATEGY_VERSION"),
        }

    def safety_gate(self):
        """Is a paper run permitted? Fail-closed: unknown == not permitted.

        This gate answers ONE question: could launching a paper run do
        something unsafe? It is not a strategy selector.

        The genuine invariants are that the bot is in paper mode and that the
        master live switch is off. Both are checked below and neither is
        weakened; an unreadable configuration still refuses outright, because
        an unknown posture is never a safe one.

        B-TIER IS DELIBERATELY NOT CHECKED HERE. It used to be, from a period
        when B-tier execution was itself disabled and any B-tier signal
        reaching execution would have been unintended. Since the A+B paper
        epoch that is no longer true: B-tier execution is an approved part of
        the strategy being paper-traded, at a reduced size multiplier, and it
        cannot place a real-money order while mode is paper and GO_LIVE is
        False - those two checks are what actually contain the risk. Treating
        an enabled B-tier as unsafe would block every paper run of the very
        strategy the epoch exists to measure.

        Note the asymmetry: B-tier being enabled is not a reason to allow a
        launch either. It is simply not a launch-safety question. Whether
        B-tier is on or off is reported to the operator by read_config() and
        rendered in the strategy summary; it is never inferred or hidden here.
        """
        cfg = self.read_config()
        reasons = []
        if not cfg["ok"]:
            return {"allowed": False,
                    "reasons": [f"configuration unreadable: {cfg['error']}"],
                    "config": cfg}
        if cfg["trading_mode"] != "paper":
            reasons.append(f"trading mode is {cfg['trading_mode']!r}, not 'paper'")
        if cfg["go_live"] is not False:
            reasons.append(f"GO_LIVE is {cfg['go_live']!r}, must be False")
        return {"allowed": not reasons, "reasons": reasons, "config": cfg}

    # ---- durable safety state ----
    def safety_state(self):
        """Latch + generation-barrier posture. Unreadable == blocking."""
        out = {"latch_engaged": UNKNOWN, "latch_reason": None,
               "generation_status": UNKNOWN, "entries_blocked": True}
        try:
            latch = self._latch()
            verdict = latch.entry_verdict(None)
            out["latch_engaged"] = verdict is not None
            out["latch_reason"] = verdict
        except Exception as e:
            out["latch_reason"] = f"latch unreadable: {type(e).__name__}: {e}"
        try:
            barrier = self._barrier()
            _token, status, _detail = barrier.read_generation()
            out["generation_status"] = status
        except Exception as e:
            out["generation_status"] = f"UNREADABLE: {type(e).__name__}"
        out["entries_blocked"] = bool(
            out["latch_engaged"] is not False
            or out["generation_status"] not in ("OK",
                                                "GENERATION_MISSING_UNINITIALIZED")
        )
        return out

    # ---- broker authentication (paper only, never returns secrets) ----
    def test_authentication(self, client_factory=None):
        """Structured auth probe. NEVER returns the key or secret.

        On any failure the caller must render broker state as UNKNOWN, not as
        an empty/zero broker state.
        """
        result = {"ok": False, "account_status": None, "equity": None,
                  "error_type": None, "broker_state": UNKNOWN}
        try:
            if client_factory is not None:
                client = client_factory()
            else:
                import os
                from alpaca.trading.client import TradingClient
                key = os.environ.get("ALPACA_API_KEY", "")
                secret = os.environ.get("ALPACA_API_SECRET", "")
                if not key or not secret:
                    result["error_type"] = "MISSING_CREDENTIALS"
                    return result
                # paper=True is pinned: this probe can never touch live.
                client = TradingClient(key, secret, paper=True)
            account = client.get_account()
        except Exception as e:
            text = f"{type(e).__name__}: {e}"
            lowered = text.lower()
            if "401" in text or "unauthor" in lowered or "forbidden" in lowered:
                result["error_type"] = "UNAUTHORIZED"
            elif "timeout" in lowered or "connection" in lowered:
                result["error_type"] = "CONNECTION_FAILED"
            else:
                result["error_type"] = type(e).__name__
            return result

        status = getattr(account, "status", None)
        equity = getattr(account, "equity", None)
        result.update({
            "ok": True,
            "account_status": str(status) if status is not None else None,
            "equity": str(equity) if equity is not None else None,
            "error_type": None,
            "broker_state": "READABLE",
        })
        return result

    # ---- last-run summary ----
    # LINE-ANCHORED equity parsers. The previous generic
    # ``equity[^0-9-]{0,20}(number)`` pattern matched THREE lines in a healthy
    # run - START, END and the [EQUITY DELTA] line - and took the last one, so
    # the delta's own "+$0.00" became the run's END equity and produced a
    # fabricated -$96,581.87 delta. Each equity fact now has its own anchored
    # pattern and can only ever be set by its own line.
    _MONEY = r"\$?\s*(-?[0-9][0-9,]*(?:\.[0-9]+)?)"
    EQUITY_START_RE = re.compile(r"\[ALPACA EQUITY START\]\s*" + _MONEY, re.I)
    EQUITY_END_RE = re.compile(r"\[ALPACA EQUITY END\]\s*" + _MONEY, re.I)
    EQUITY_DELTA_RE = re.compile(
        r"\[EQUITY DELTA\]\s*([+-])?\s*\$?\s*(-?[0-9][0-9,]*(?:\.[0-9]+)?)", re.I)
    # Tolerance for agreement between the bot's own delta and start/end.
    EQUITY_DELTA_TOLERANCE = 0.01

    # End-of-run broker summary. These are what a NORMAL run prints. The
    # cleanup-mode tokens (open_positions=[...] / working_orders=[...]) are only
    # emitted inside ACCOUNT CLEANUP MODE, so requiring them classified every
    # healthy run as FAILED_BROKER_STATE_UNKNOWN.
    POSITIONS_SUMMARY_RE = re.compile(
        r"^\s*Symbols with open Alpaca positions\s*:\s*(.*?)\s*$", re.I)
    ORDERS_SUMMARY_RE = re.compile(
        r"^\s*Symbols with open Alpaca orders\s*:\s*(.*?)\s*$", re.I)
    ORDERS_SUBMITTED_SUMMARY_RE = re.compile(
        r"^\s*Alpaca orders submitted this run\s*:\s*(.*?)\s*$", re.I)

    @staticmethod
    def _money(raw):
        """'96,581.87' -> 96581.87. None when it is not a number.

        Returns 0.0 for a genuine '0.00' - an explicitly printed zero is a
        real value, and callers must test ``is None``, never truthiness.
        """
        try:
            return float(str(raw).replace(",", "").strip())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_symbol_list(raw):
        """'NONE' -> [] (verified empty); 'AAPL, MSFT' -> ['AAPL', 'MSFT'].

        Returns None when the text carries no verdict, so an unparsable line
        can never be mistaken for a verified empty broker state.
        """
        text = (raw or "").strip()
        if not text:
            return None
        if text.upper().strip("()") == "NONE":
            return []
        items = [x.strip().strip("'\"") for x in text.split(",") if x.strip()]
        return items or None

    def summarize_run(self, lines, run_record=None):
        """Parse a bounded run summary out of captured console lines.

        Anything not positively observed stays UNKNOWN. A broker query that
        failed is reported as UNKNOWN with the reason - never as zero.
        """
        run_record = run_record or {}
        text_lines = [redact(str(x.get("text", x))) for x in (lines or [])]

        summary = {
            "started_at": run_record.get("started_at"),
            "ended_at": run_record.get("ended_at"),
            "exit_code": run_record.get("exit_code"),
            "status": run_record.get("status", UNKNOWN),
            "manually_stopped": bool(run_record.get("manually_stopped")),
            "equity_start": UNKNOWN, "equity_end": UNKNOWN,
            "equity_delta": UNKNOWN,
            "orders_submitted": 0,
            "orders_submitted_reported": UNKNOWN,
            "open_positions": UNKNOWN, "open_orders": UNKNOWN,
            "open_positions_display": UNKNOWN, "open_orders_display": UNKNOWN,
            "positions_verified": False, "orders_verified": False,
            "pending_orders": UNKNOWN,
            "closest_symbol": UNKNOWN,
            "auth_errors": [], "broker_errors": [],
            "auth_failed": False,
            "cached_data_used": False,
            "parser_warnings": [],
            "parsed_lines": len(text_lines),
        }

        # Each equity fact is parsed independently. None means "not observed";
        # 0.0 means an explicitly printed zero. Never conflate the two.
        equity_start = None
        equity_end = None
        equity_delta_reported = None

        for line in text_lines:
            low = line.lower()
            if any(marker in low for marker in AUTH_FAILURE_MARKERS):
                summary["auth_errors"].append(line[:300])
                summary["auth_failed"] = True
            if (("[alpaca" in low and "error" in low)
                    or any(marker in low for marker in BROKER_FAILURE_MARKERS)):
                summary["broker_errors"].append(line[:300])
            if "[order submitted]" in low or "[bracket submit]" in low:
                summary["orders_submitted"] += 1
            if "cache=true" in low or "[data] cache hit" in low:
                summary["cached_data_used"] = True

            # --- equity: delta FIRST, so a delta line can never fall through
            #     into the start/end parsers. A delta line carries its own
            #     "start=$... -> end=$..." text and must populate NEITHER.
            m = self.EQUITY_DELTA_RE.search(line)
            if m:
                value = self._money(m.group(2))
                if value is not None:
                    equity_delta_reported = -value if m.group(1) == "-" else value
            else:
                m = self.EQUITY_START_RE.search(line)
                if m:
                    value = self._money(m.group(1))
                    if value is not None and equity_start is None:
                        equity_start = value          # first start line wins
                m = self.EQUITY_END_RE.search(line)
                if m:
                    value = self._money(m.group(1))
                    if value is not None:
                        equity_end = value            # last end line wins

            # --- broker state: the NORMAL end-of-run summary lines
            m = self.POSITIONS_SUMMARY_RE.match(line)
            if m:
                parsed = self._parse_symbol_list(m.group(1))
                if parsed is not None:
                    summary["open_positions"] = parsed
                    summary["positions_verified"] = True
            m = self.ORDERS_SUMMARY_RE.match(line)
            if m:
                parsed = self._parse_symbol_list(m.group(1))
                if parsed is not None:
                    summary["open_orders"] = parsed
                    summary["orders_verified"] = True
            m = self.ORDERS_SUBMITTED_SUMMARY_RE.match(line)
            if m:
                parsed = self._parse_symbol_list(m.group(1))
                if parsed is not None:
                    summary["orders_submitted_reported"] = len(parsed)

            # --- broker state: the ACCOUNT CLEANUP MODE tokens. Still honoured
            #     when present, but no longer REQUIRED for a normal run.
            m = re.search(r"pending_orders=\[([^\]]*)\]", line)
            if m:
                items = [x.strip().strip("'\"") for x in m.group(1).split(",")
                         if x.strip()]
                summary["pending_orders"] = items
            m = re.search(r"open_positions=\[([^\]]*)\]", line)
            if m:
                items = [x.strip().strip("'\"") for x in m.group(1).split(",")
                         if x.strip()]
                summary["open_positions"] = items
                summary["positions_verified"] = True
            m = re.search(r"working_orders=\[([^\]]*)\]", line)
            if m:
                items = [x.strip().strip("'\"") for x in m.group(1).split(",")
                         if x.strip()]
                summary["open_orders"] = items
                summary["orders_verified"] = True
            m = re.search(r"\[ENTRY DIAGNOSTIC\] symbol=(\w+)", line)
            if m and summary["closest_symbol"] == UNKNOWN:
                summary["closest_symbol"] = m.group(1)

        # Equity is reported ONLY from its own anchored line. A missing end
        # value stays UNKNOWN - never zero - and a delta is only produced when
        # BOTH ends were positively parsed.
        if equity_start is not None:
            summary["equity_start"] = equity_start
        if equity_end is not None:
            summary["equity_end"] = equity_end
        if equity_start is not None and equity_end is not None:
            arithmetic = round(equity_end - equity_start, 2)
            if equity_delta_reported is None:
                summary["equity_delta"] = arithmetic
            elif abs(equity_delta_reported - arithmetic) <= self.EQUITY_DELTA_TOLERANCE:
                # The bot's own figure agrees; prefer it for display.
                summary["equity_delta"] = round(equity_delta_reported, 2)
            else:
                # Conflict: keep the independently parsed ends, show the
                # arithmetic delta, and say so out loud.
                summary["equity_delta"] = arithmetic
                summary["parser_warnings"].append("EQUITY_DELTA_MISMATCH")
        elif equity_delta_reported is not None:
            # A delta with no verified ends is not enough to report anything.
            summary["parser_warnings"].append("EQUITY_DELTA_WITHOUT_ENDS")

        if (summary["orders_submitted_reported"] != UNKNOWN
                and summary["orders_submitted_reported"] != summary["orders_submitted"]):
            summary["parser_warnings"].append("ORDERS_SUBMITTED_MISMATCH")

        # A broker/auth failure invalidates every broker-derived value - even
        # one that was positively parsed. If the broker rejected or dropped a
        # query, nothing the run "saw" can be trusted.
        if summary["auth_errors"] or summary["broker_errors"]:
            reason = ("authentication failed" if summary["auth_errors"]
                      else "broker query failed")
            summary["positions_verified"] = False
            summary["orders_verified"] = False
            summary["open_positions"] = f"{UNKNOWN} - {reason}"
            summary["open_orders"] = f"{UNKNOWN} - {reason}"

        summary["open_positions_display"] = self.display_symbols(
            summary["open_positions"], summary["positions_verified"])
        summary["open_orders_display"] = self.display_symbols(
            summary["open_orders"], summary["orders_verified"])

        # SEMANTIC CLASSIFICATION - overrides exit_code == 0.
        summary["status"] = self.classify_run(summary, run_record)
        summary["failed"] = summary["status"] in FAILURE_STATUSES
        summary["verified"] = summary["status"] == STATUS_OK
        return summary

    @staticmethod
    def display_symbols(value, verified):
        """Render a broker symbol list for the panel.

        A VERIFIED empty state reads "NONE"; anything unverified keeps its
        UNKNOWN text. An unverified value can never render as NONE.
        """
        if not verified:
            return value if str(value).startswith(UNKNOWN) else UNKNOWN
        if isinstance(value, (list, tuple)):
            return ", ".join(str(x) for x in value) if value else "NONE"
        return str(value)

    @staticmethod
    def _run_observed(summary, run_record):
        """Did a run actually happen? An empty record means none ever did."""
        for key in RUN_IDENTITY_KEYS:
            if run_record.get(key) is not None:
                return True
        return bool(summary.get("parsed_lines"))

    @staticmethod
    def _state_verified(summary, which):
        """Was this broker state positively observed?

        Prefers the explicit flag the parser sets. Falls back to inspecting the
        value so a hand-built summary (tests, callers of classify_run alone)
        still classifies correctly.
        """
        flag = summary.get(f"{which}_verified")
        if flag is not None:
            return bool(flag)
        value = summary.get("open_positions" if which == "positions"
                            else "open_orders")
        text = str(value)
        return not (value is None or text == UNKNOWN or text.startswith(UNKNOWN))

    @staticmethod
    def classify_run(summary, run_record=None):
        """Terminal verdict for a run. Exit code alone can never mean success.

        Precedence (most diagnostic first):
          NO_RUN                       nothing has run yet - not a failure,
          FAILED_BROKER_AUTH           the broker rejected us, so nothing the
                                       run "saw" can be trusted,
          FAILED_BROKER_STATE_UNKNOWN  a broker query demonstrably failed,
          STOPPED                      the operator stopped it,
          RUNNING                      still in flight,
          FAILED                       non-zero / unknown exit code,
          INCOMPLETE_SUMMARY           exited 0, no failure evidence, but the
                                       end-of-run broker summary was never
                                       observed - unverifiable, so not OK,
          OK                           exited 0 AND positions and orders were
                                       both positively observed.

        FAILED_BROKER_STATE_UNKNOWN is reserved for EVIDENCE of a failed broker
        query. It used to fire on the mere ABSENCE of cleanup-mode-only tokens,
        which meant every healthy run was reported as a broker failure.
        """
        run_record = run_record or {}
        summary = summary or {}

        if not StatusReader._run_observed(summary, run_record):
            return STATUS_NO_RUN

        auth_errors = len(summary.get("auth_errors") or [])
        broker_errors = len(summary.get("broker_errors") or [])

        if auth_errors > 0 or summary.get("auth_failed"):
            # The supervisor verified this exact environment moments earlier,
            # so a child auth failure is a MISMATCH, not a plain auth failure.
            if run_record.get("preflight_ok"):
                return STATUS_CHILD_BROKER_AUTH_MISMATCH
            return STATUS_FAILED_BROKER_AUTH

        if broker_errors > 0:
            return STATUS_FAILED_BROKER_STATE_UNKNOWN

        if run_record.get("manually_stopped"):
            return STATUS_STOPPED

        exit_code = run_record.get("exit_code", summary.get("exit_code"))
        if exit_code is None:
            # Still running, or the outcome was never observed. Either way this
            # is not a success.
            return (STATUS_RUNNING if run_record.get("status") == "running"
                    else STATUS_FAILED)
        if exit_code != 0:
            return STATUS_FAILED

        if not (StatusReader._state_verified(summary, "positions")
                and StatusReader._state_verified(summary, "orders")):
            return STATUS_INCOMPLETE_SUMMARY
        return STATUS_OK

    # ---- pre-launch broker readiness ----
    def broker_readiness(self, client_factory=None, environ=None):
        """Fresh paper auth probe PLUS position and order reads.

        Every one of account / positions / orders must succeed. A readable
        account balance alone is explicitly NOT sufficient - the launch gate
        requires position and order visibility too, because a run that cannot
        see its own exposure cannot verify protection.
        """
        result = {
            "ok": False, "auth_ok": False, "account_ok": False,
            "positions_ok": False, "orders_ok": False,
            "account_status": None, "equity": None,
            "error_type": None, "failures": [],
            "broker_state": UNKNOWN,
        }

        try:
            if client_factory is not None:
                client = client_factory()
            else:
                import os
                from alpaca.trading.client import TradingClient
                # SAME source the child process receives, so the probe and the
                # child can never disagree about which credentials are in play.
                source = os.environ if environ is None else environ
                key = source.get("ALPACA_API_KEY", "")
                secret = source.get("ALPACA_API_SECRET", "")
                if not key or not secret:
                    result["error_type"] = "MISSING_CREDENTIALS"
                    result["failures"].append("credentials are not configured")
                    return result
                client = TradingClient(key, secret, paper=True)
        except Exception as e:
            result["error_type"] = type(e).__name__
            result["failures"].append(f"client construction failed: {type(e).__name__}")
            return result

        # 1. account / auth
        try:
            account = client.get_account()
            result["auth_ok"] = True
            result["account_ok"] = account is not None
            status = getattr(account, "status", None)
            equity = getattr(account, "equity", None)
            result["account_status"] = str(status) if status is not None else None
            result["equity"] = str(equity) if equity is not None else None
            if account is None:
                result["failures"].append("account retrieval returned nothing")
        except Exception as e:
            text = f"{type(e).__name__}: {e}".lower()
            result["error_type"] = ("UNAUTHORIZED"
                                    if any(m in text for m in AUTH_FAILURE_MARKERS)
                                    else type(e).__name__)
            result["failures"].append(f"account retrieval failed ({result['error_type']})")
            return result

        # 2. positions
        try:
            positions = client.get_all_positions()
            result["positions_ok"] = positions is not None
            if positions is None:
                result["failures"].append("positions retrieval returned nothing")
        except Exception as e:
            result["failures"].append(f"positions retrieval failed ({type(e).__name__})")
            if result["error_type"] is None:
                result["error_type"] = type(e).__name__

        # 3. orders
        try:
            orders = client.get_orders()
            result["orders_ok"] = orders is not None
            if orders is None:
                result["failures"].append("orders retrieval returned nothing")
        except Exception as e:
            result["failures"].append(f"orders retrieval failed ({type(e).__name__})")
            if result["error_type"] is None:
                result["error_type"] = type(e).__name__

        result["ok"] = bool(result["auth_ok"] and result["account_ok"]
                            and result["positions_ok"] and result["orders_ok"])
        result["broker_state"] = "READABLE" if result["ok"] else UNKNOWN
        return result

    # ---- logs directory ----
    def logs_directory(self):
        """Resolved logs dir, guaranteed to sit inside the project root."""
        logs = (self.project_root / "logs").resolve()
        if logs != self.project_root and self.project_root not in logs.parents:
            raise ValueError("resolved logs directory escapes the project root")
        return logs

    @staticmethod
    def secret_keys():
        """Names only. Values are NEVER read or returned by this class."""
        return list(SECRET_ENV_KEYS)

    @staticmethod
    def now_iso():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
