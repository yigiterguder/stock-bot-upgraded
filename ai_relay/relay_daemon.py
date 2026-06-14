"""
Bounded local daemon supervisor for the AI relay autonomous runner.

This is the "fully automatic" front end the operator asked for, built **without
removing any of the existing safety**. It does not re-implement the Claude <->
OpenAI relay; it is a thin, supervised loop *around* the existing
``autonomous_runner`` — it runs that runner cycle after cycle, unattended, with a
sleep between cycles, and stops the instant anything is not GREEN.

What it adds over ``autonomous_runner`` is only the daemon layer:
  * it runs the runner repeatedly (cross-cycle), so the operator does not have to
    re-launch it by hand, and
  * it sleeps a configurable interval between cycles, and
  * it can optionally auto-commit GREEN changes before an opt-in push.

What it deliberately does NOT change — every existing guardrail is preserved
because each cycle is just a call to the unchanged ``autonomous_runner.main``:
  * **Cost-safe.** The relay review is DRY-RUN by default. A real (billed) OpenAI
    review happens only with the explicit ``--real-review`` flag, which is passed
    straight through to the runner (and thence to the pipeline's ``--yes-real``
    explicit confirmation). The daemon adds no new billed path.
  * **Bounded, never truly infinite.** Each cycle's inner loop is still the
    runner's own hard cap (3 iterations). The daemon adds two more bounds on top:
    a ``--max-cycles`` hard cap (``MAX_CYCLES_CAP``) and an optional wall-clock
    ``--max-runtime`` budget. A request below 1 cycle fails closed; above the cap
    is clamped. So it is supervised, not a runaway.
  * **Fail-closed.** The runner returns 0 only when a cycle ends GREEN/PROCEED;
    anything else (YELLOW/HOLD, RED/ESCALATE, a tripped STOP.lock, a failed
    verifier, a no-op Claude run, a changed-file-policy violation) is a non-zero
    return. The daemon stops immediately on any non-zero return and propagates it.
    It also re-checks ``STOP.lock`` before every cycle and refuses to start one.
  * **Never edits trading runtime, never calls a model directly.** The daemon
    reads only whether ``STOP.lock`` exists and sleeps; all repo work, git, Claude,
    verifiers, analysis and the relay pipeline happen inside the unchanged runner.
    It uses no network of its own, reads no API keys, and changes no trading /
    config / risk / order / broker / live / account / readiness behaviour.

Unattended GREEN push (opt-in, off by default)
----------------------------------------------
The daemon can also **push** a GREEN cycle's local commit, so the operator can run
it fully unattended end-to-end. This is **off by default** (the bare daemon still
never pushes) and is gated hard:
  * It requires **both** ``--auto-push`` and the typed ``--yes-push`` confirmation;
    ``--auto-push`` without ``--yes-push`` fails closed.
  * The push itself is delegated to ``auto_push.push_green`` — the one relay
    component allowed to run ``git push`` — which is **fast-forward only, never
    force**, pushes **only committed work** (a dirty tree fails closed), only when
    every file in the unpushed commits is classified **GREEN** by the existing
    ``escalation_policy`` (``--allow-sensitive-push`` is the only override), and
    only to an **existing** remote branch. A failed/refused push stops the daemon
    fail-closed. The daemon re-checks ``STOP.lock`` immediately before each push.
The daemon never stages or commits anything itself; it only pushes a commit Claude
already made during the (unchanged) runner cycle.

Because the runner's no-op guard fails closed when Claude makes no change, the
daemon naturally **stops when there is nothing left to do** (an exhausted work
queue produces a no-op cycle -> non-zero -> stop). That is intentional: a
"finished" daemon stops and asks for a human rather than spinning.

Run:  python ai_relay/relay_daemon.py                       (DRY-RUN, no push)
      python ai_relay/relay_daemon.py --max-cycles 10 --interval 120
      python ai_relay/relay_daemon.py --max-runtime 1800     (stop after 30 min)
      python ai_relay/relay_daemon.py --real-review          (billed; per-cycle review)
      python ai_relay/relay_daemon.py --auto-push --yes-push (unattended GREEN push)
      python ai_relay/relay_daemon.py --claude-cmd claude.cmd
"""

from __future__ import annotations

import argparse
import subprocess
import time
from pathlib import Path
from typing import Callable, NoReturn, Optional, Sequence

BASE = Path(__file__).resolve().parent          # .../ai_relay
import sys
sys.path.insert(0, str(BASE))
import autonomous_runner as ar  # noqa: E402  (delegate target; do not duplicate it)
import auto_push as ap          # noqa: E402  (the ONLY component allowed to git push)


STOP_LOCK = ar.STOP_LOCK                         # the single safety sentinel

# Daemon-layer bounds. The runner keeps its own 3-iteration inner cap; these only
# bound how many times, and for how long, the daemon re-runs it.
DEFAULT_INTERVAL = 60                            # seconds between cycles
DEFAULT_MAX_CYCLES = 5                           # supervised default
MAX_CYCLES_CAP = 50                              # hard cap; the daemon can never exceed this
DEFAULT_MAX_RUNTIME = 3600                       # wall-clock budget (s); 0 disables it
DEFAULT_ITERATIONS_PER_CYCLE = 1                 # passed to the runner's --max-iterations


def fail_closed(reason: str) -> NoReturn:
    print(f"RELAY-DAEMON FAIL-CLOSED: {reason}")
    raise SystemExit(2)


# --------------------------------------------------------------------------- #
# bounds (fail-closed / clamped, like the rest of the relay)
# --------------------------------------------------------------------------- #
def effective_cycles(requested: int) -> int:
    if requested < 1:
        fail_closed("--max-cycles must be >= 1")
    if requested > MAX_CYCLES_CAP:
        print(f"--max-cycles {requested} exceeds the hard cap {MAX_CYCLES_CAP}; "
              f"clamping to {MAX_CYCLES_CAP}.")
        return MAX_CYCLES_CAP
    return requested


def validate_interval(interval: float) -> float:
    if interval < 0:
        fail_closed("--interval must be >= 0")
    return interval


def validate_max_runtime(max_runtime: float) -> float:
    if max_runtime < 0:
        fail_closed("--max-runtime must be >= 0 (0 disables the wall-clock budget)")
    return max_runtime


def stop_lock_present() -> bool:
    return STOP_LOCK.exists()


def resolve_push_enabled(auto_commit: bool, auto_push: bool, yes_push: bool) -> bool:
    """Decide whether unattended push is enabled — fail-closed and explicit.

    Push is enabled ONLY when the operator passed ``--auto-commit``, ``--auto-push``
    and the typed ``--yes-push`` confirmation. This prevents "push with nothing
    to push" loops: the daemon must be explicitly allowed to create the GREEN
    commit before it is allowed to push it.
    """
    if not auto_push:
        return False
    if not auto_commit:
        fail_closed("--auto-push requires --auto-commit so GREEN work is committed "
                    "before the unattended push")
    if not yes_push:
        fail_closed("--auto-push requires the explicit --yes-push confirmation "
                    "to enable unattended pushing")
    return True


def _invoke_push(pusher: Callable[..., object], **kwargs: object) -> int:
    """Call the GREEN auto-pusher, normalising its result/SystemExit to an int.

    Mirrors ``_invoke_runner``: a non-zero return or a fail-closed ``SystemExit``
    is a stop signal the daemon propagates.
    """
    try:
        result = pusher(**kwargs)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    return int(result) if isinstance(result, int) else (0 if result is None else 1)



# --------------------------------------------------------------------------- #
# GREEN auto-commit helpers (opt-in)
# --------------------------------------------------------------------------- #
AUTO_COMMIT_MESSAGE = "Auto relay GREEN task"

_RUNTIME_ARTIFACT_PREFIXES = (
    "reports/",
    "ai_relay/tasks/",
)
_RUNTIME_ARTIFACT_NAMES = (
    "execution_journal_stock_1h_v1.csv",
    "closed_trades.csv",
    "paper_state.json",
    "state.json",
)
_EXACT_PROTECTED_FILES = (
    "stock_bot_1h.py",
    "strategy_config.json",
)
_SECRET_MARKERS = (
    ".env",
    "secret",
    "secrets",
    "credential",
    "credentials",
    "api_key",
    "apikey",
    "token",
)
_SENSITIVE_CODE_MARKERS = (
    "broker",
    "order",
    "orders",
    "submit",
    "cancel",
    "replace",
    "risk",
    "sizing",
    "live",
    "account",
    "readiness",
    "config",
)


def _repo_root() -> Path:
    return BASE.parent


def _norm_git_path(path: str) -> str:
    return path.replace("\\", "/").strip()


def _run_git(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=_repo_root(),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def _run_python_script(script: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script)],
        cwd=_repo_root(),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def _changed_files() -> list[str]:
    result = _run_git(["status", "--porcelain"])
    if result.returncode != 0:
        fail_closed(f"git status failed during auto-commit check:\n{result.stdout}")
    files: list[str] = []
    for raw in result.stdout.splitlines():
        if not raw.strip():
            continue
        path = raw[3:] if len(raw) > 3 else raw
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        files.append(_norm_git_path(path))
    return files


def _is_protected_auto_commit_path(path: str) -> bool:
    """Return True for paths the daemon must never commit unattended.

    This is intentionally conservative for runtime/config/secrets while still
    allowing GREEN relay/verifier/docs tasks. The autonomous runner's own
    changed-file policy remains the primary per-task allowlist; this is the
    daemon's extra cross-task guard.
    """
    p = _norm_git_path(path)
    lower = p.lower()
    name = Path(lower).name

    if lower in _EXACT_PROTECTED_FILES or name in _EXACT_PROTECTED_FILES:
        return True
    if lower in _RUNTIME_ARTIFACT_NAMES or name in _RUNTIME_ARTIFACT_NAMES:
        return True
    if any(lower.startswith(prefix) for prefix in _RUNTIME_ARTIFACT_PREFIXES):
        return True
    if any(marker in lower for marker in _SECRET_MARKERS):
        return True

    # Verifiers/docs/audits are GREEN-side artifacts even when their names
    # mention "order", "risk", etc. Production/runtime files are not.
    if name.startswith("verify_") and lower.endswith(".py"):
        return False
    if lower.endswith((".md", ".txt")):
        return False
    if lower.startswith("ai_relay/") and lower.endswith(".py"):
        return False

    if lower.endswith((".py", ".json", ".toml", ".yaml", ".yml", ".ini", ".cfg")):
        return any(marker in lower for marker in _SENSITIVE_CODE_MARKERS)

    return False


def _run_all_verify_scripts() -> int:
    scripts = sorted(_repo_root().glob("verify_*.py"))
    for script in scripts:
        print(f"[daemon auto-commit] RUN {script.name}")
        result = _run_python_script(script)
        if result.stdout:
            print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
        if result.returncode != 0:
            print(f"[daemon auto-commit] verifier failed: {script.name}")
            return result.returncode
    return 0


def commit_green_changes(message: str = AUTO_COMMIT_MESSAGE) -> int:
    """Commit the current GREEN working-tree changes, fail-closed.

    This is only called when the operator explicitly passes ``--auto-commit`` and
    only after the autonomous runner has returned GREEN/PROCEED. It re-runs local
    checks before staging anything and refuses runtime/config/risk/live/order/
    broker/readiness/secret paths.
    """
    changed = _changed_files()
    if not changed:
        print("[daemon auto-commit] no working-tree changes to commit.")
        return 0

    protected = [p for p in changed if _is_protected_auto_commit_path(p)]
    if protected:
        print("[daemon auto-commit] protected paths changed; refusing unattended commit:")
        for p in protected:
            print(f"  - {p}")
        return 2

    code = _run_all_verify_scripts()
    if code != 0:
        return code

    analysis = _run_python_script(_repo_root() / "run_analysis.py")
    if analysis.stdout:
        print(analysis.stdout, end="" if analysis.stdout.endswith("\n") else "\n")
    if analysis.returncode != 0:
        print("[daemon auto-commit] run_analysis.py failed; refusing commit.")
        return analysis.returncode

    diff_check = _run_git(["diff", "--check"])
    if diff_check.stdout:
        print(diff_check.stdout, end="" if diff_check.stdout.endswith("\n") else "\n")
    if diff_check.returncode != 0:
        print("[daemon auto-commit] git diff --check failed; refusing commit.")
        return diff_check.returncode

    changed = _changed_files()
    protected = [p for p in changed if _is_protected_auto_commit_path(p)]
    if protected:
        print("[daemon auto-commit] protected paths changed after checks; refusing commit:")
        for p in protected:
            print(f"  - {p}")
        return 2
    if not changed:
        print("[daemon auto-commit] checks left no changes to commit.")
        return 0

    add = _run_git(["add", "--", *changed])
    if add.stdout:
        print(add.stdout, end="" if add.stdout.endswith("\n") else "\n")
    if add.returncode != 0:
        print("[daemon auto-commit] git add failed; refusing commit.")
        return add.returncode

    staged_check = _run_git(["diff", "--cached", "--check"])
    if staged_check.stdout:
        print(staged_check.stdout, end="" if staged_check.stdout.endswith("\n") else "\n")
    if staged_check.returncode != 0:
        print("[daemon auto-commit] staged diff check failed; refusing commit.")
        return staged_check.returncode

    staged = _run_git(["diff", "--cached", "--quiet"])
    if staged.returncode == 0:
        print("[daemon auto-commit] nothing staged; no commit created.")
        return 0
    if staged.returncode not in (0, 1):
        print("[daemon auto-commit] staged diff inspection failed; refusing commit.")
        return staged.returncode

    commit = _run_git(["commit", "-m", message])
    if commit.stdout:
        print(commit.stdout, end="" if commit.stdout.endswith("\n") else "\n")
    if commit.returncode != 0:
        print("[daemon auto-commit] git commit failed.")
        return commit.returncode

    print("[daemon auto-commit] committed GREEN changes.")
    return 0


def _invoke_committer(committer: Callable[..., object], **kwargs: object) -> int:
    try:
        result = committer(**kwargs)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    return int(result) if isinstance(result, int) else (0 if result is None else 1)



# --------------------------------------------------------------------------- #
# the runner invocation for one cycle (delegates to the UNCHANGED runner)
# --------------------------------------------------------------------------- #
def build_runner_argv(
    *,
    real_review: bool,
    iterations_per_cycle: int,
    permission_mode: str,
    claude_cmd: Optional[str],
    allow_api_env: bool,
) -> list[str]:
    """The argv passed to autonomous_runner.main for each cycle.

    Only the runner's own, already-safe flags are ever assembled here — the
    daemon adds no new flag and no new billed path. The runner validates
    iterations/permission-mode itself (single source of truth).
    """
    argv: list[str] = ["--max-iterations", str(iterations_per_cycle)]
    if real_review:
        argv.append("--real-review")             # billed; same path as a manual runner call
    if permission_mode:
        argv += ["--claude-permission-mode", permission_mode]
    if claude_cmd:
        argv += ["--claude-cmd", claude_cmd]
    if allow_api_env:
        argv.append("--allow-claude-api-env")
    return argv


def _invoke_runner(runner: Callable[[list[str]], object], argv: list[str]) -> int:
    """Call the runner for one cycle, normalising its result/SystemExit to an int.

    The runner returns 0 on a GREEN cycle and otherwise either returns a non-zero
    code or raises SystemExit (its ``fail_closed``). Either way a non-zero result
    is a fail-closed stop signal for the daemon.
    """
    try:
        result = runner(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    return int(result) if isinstance(result, int) else (0 if result is None else 1)


# --------------------------------------------------------------------------- #
# the supervised daemon loop
# --------------------------------------------------------------------------- #
def run_daemon(
    *,
    real_review: bool = False,
    interval: float = DEFAULT_INTERVAL,
    max_cycles: int = DEFAULT_MAX_CYCLES,
    max_runtime: float = DEFAULT_MAX_RUNTIME,
    iterations_per_cycle: int = DEFAULT_ITERATIONS_PER_CYCLE,
    permission_mode: str = ar.DEFAULT_PERMISSION_MODE,
    claude_cmd: Optional[str] = None,
    allow_api_env: bool = False,
    auto_commit: bool = False,
    auto_push: bool = False,
    yes_push: bool = False,
    push_remote: str = ap.DEFAULT_REMOTE,
    push_branch: Optional[str] = None,
    allow_sensitive_push: bool = False,
    runner: Callable[[list[str]], object] = ar.main,
    committer: Callable[..., object] = commit_green_changes,
    pusher: Callable[..., object] = ap.push_green,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    is_stopped: Callable[[], bool] = stop_lock_present,
) -> int:
    """Run the autonomous runner cycle-after-cycle, fail-closed, bounded.

    Returns 0 only when the daemon stops cleanly (the cycle or runtime budget was
    reached and every cycle ran GREEN). Any non-zero runner result, a failed
    opt-in push, or a STOP.lock seen before a cycle, stops the daemon with a
    non-zero return.
    """
    total_cycles = effective_cycles(max_cycles)
    interval = validate_interval(interval)
    max_runtime = validate_max_runtime(max_runtime)
    push_enabled = resolve_push_enabled(auto_commit, auto_push, yes_push)

    argv = build_runner_argv(
        real_review=real_review,
        iterations_per_cycle=iterations_per_cycle,
        permission_mode=permission_mode,
        claude_cmd=claude_cmd,
        allow_api_env=allow_api_env,
    )

    if push_enabled:
        push_desc = (f"ENABLED -> {push_remote}/{push_branch or '<current branch>'} "
                     f"(GREEN-only{', sensitive override' if allow_sensitive_push else ''}, "
                     "fast-forward, no force)")
    else:
        push_desc = "DISABLED (never pushes)"

    print("=" * 72)
    print(f" AI RELAY DAEMON — review mode: "
          f"{'REAL (billed)' if real_review else 'DRY-RUN'}")
    print(f" cycles: up to {total_cycles} | interval: {interval}s | "
          f"runtime budget: {('%ds' % max_runtime) if max_runtime else 'disabled'}")
    print(f" auto-commit: {'ENABLED' if auto_commit else 'DISABLED'}")
    print(f" unattended push: {push_desc}")
    print(f" runner argv per cycle: autonomous_runner {' '.join(argv)}")
    print("=" * 72)

    start = clock()
    for cycle in range(1, total_cycles + 1):
        # Wall-clock budget is checked BEFORE starting a cycle, so we never begin
        # a (possibly billed) cycle once the budget is spent.
        if max_runtime and (clock() - start) >= max_runtime:
            print(f"\nRuntime budget of {max_runtime:.0f}s reached before cycle "
                  f"{cycle}; stopping cleanly. No new cycle started.")
            return 0

        # STOP.lock is re-checked before every cycle — the runner checks it too,
        # but the daemon refuses to even launch a cycle while it exists.
        if is_stopped():
            fail_closed("STOP.lock present — hard stop; human approval required")

        print(f"\n========== daemon cycle {cycle}/{total_cycles} ==========")
        code = _invoke_runner(runner, argv)
        if code != 0:
            print(f"\nCycle {cycle} runner returned {code} (not GREEN/PROCEED) — "
                  "daemon STOPS fail-closed. Inspect with "
                  "`python ai_relay/relay_operator.py show-next`. No push performed.")
            return code

        print(f"[daemon] cycle {cycle}/{total_cycles} GREEN/PROCEED.")

        # Unattended GREEN commit (opt-in). Only after a GREEN cycle. It re-runs
        # local verifiers/analysis and refuses protected paths before staging.
        if auto_commit:
            if is_stopped():
                fail_closed("STOP.lock present before auto-commit — hard stop; "
                            "human approval required")
            print(f"[daemon] cycle {cycle}: attempting unattended GREEN commit...")
            commit_code = _invoke_committer(
                committer,
                message=AUTO_COMMIT_MESSAGE,
            )
            if commit_code != 0:
                print(f"\nCycle {cycle} auto-commit returned {commit_code} "
                      "(refused/failed) — daemon STOPS fail-closed. Inspect git "
                      "state and the auto-commit reason above. No push performed.")
                return commit_code
            print(f"[daemon] cycle {cycle}/{total_cycles} auto-commit complete.")

        # Unattended GREEN push (opt-in). Only after a GREEN cycle, and only when
        # explicitly enabled. STOP.lock is re-checked immediately before the push;
        # the push itself (auto_push.push_green) is fast-forward-only, GREEN-only,
        # committed-work-only, and fails closed on anything unsafe.
        if push_enabled:
            if is_stopped():
                fail_closed("STOP.lock present before push — hard stop; "
                            "human approval required")
            print(f"[daemon] cycle {cycle}: attempting unattended GREEN push...")
            push_code = _invoke_push(
                pusher,
                remote=push_remote,
                branch=push_branch,
                allow_sensitive=allow_sensitive_push,
            )
            if push_code != 0:
                print(f"\nCycle {cycle} push returned {push_code} (refused/failed) — "
                      "daemon STOPS fail-closed. Inspect git state and the auto-push "
                      "reason above. No further cycles run.")
                return push_code
            print(f"[daemon] cycle {cycle}/{total_cycles} pushed.")

        if cycle < total_cycles and interval:
            # Don't sleep past the runtime budget.
            if max_runtime and (clock() - start) + interval >= max_runtime:
                print(f"[daemon] next interval would exceed the runtime budget; "
                      "stopping cleanly. No new cycle started.")
                return 0
            print(f"[daemon] sleeping {interval}s before the next cycle...")
            sleep(interval)

    print(f"\nDaemon finished: {total_cycles} cycle(s), all GREEN/PROCEED. "
          f"{'GREEN commits pushed per cycle.' if push_enabled else 'No push performed.'}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bounded daemon supervisor that runs the AI relay autonomous "
        "runner cycle-after-cycle, unattended, fail-closed. DRY-RUN review by "
        "default; --real-review is the only billed path (passed through to the "
        "runner). It never commits unless you opt in with --auto-commit and never pushes unless you opt in with --auto-push --yes-push "
        "(fast-forward-only, GREEN-only, committed-work-only), and changes no "
        "trading behaviour."
    )
    parser.add_argument(
        "--real-review", action="store_true",
        help="run each cycle's relay review for real (billed OpenAI; passed "
        "through to the runner's --real-review). Default is a free DRY-RUN.",
    )
    parser.add_argument(
        "--interval", type=float, default=DEFAULT_INTERVAL, metavar="SECONDS",
        help=f"seconds to sleep between cycles (default {DEFAULT_INTERVAL}; >= 0).",
    )
    parser.add_argument(
        "--max-cycles", type=int, default=DEFAULT_MAX_CYCLES,
        help=f"how many cycles to run (default {DEFAULT_MAX_CYCLES}, hard cap "
        f"{MAX_CYCLES_CAP}). < 1 fails closed; above the cap is clamped.",
    )
    parser.add_argument(
        "--max-runtime", type=float, default=DEFAULT_MAX_RUNTIME, metavar="SECONDS",
        help=f"wall-clock budget in seconds (default {DEFAULT_MAX_RUNTIME}); a new "
        "cycle is not started once it is reached. 0 disables this budget (the "
        "--max-cycles cap still bounds the run).",
    )
    parser.add_argument(
        "--iterations-per-cycle", type=int, default=DEFAULT_ITERATIONS_PER_CYCLE,
        metavar="N",
        help="passed to the runner's --max-iterations each cycle (default "
        f"{DEFAULT_ITERATIONS_PER_CYCLE}; the runner hard-caps it at {ar.MAX_ITER_CAP}).",
    )
    parser.add_argument(
        "--claude-cmd", default=None, metavar="PATH-OR-COMMAND",
        help="passed through to the runner: Claude Code CLI command/path (no shell).",
    )
    parser.add_argument(
        "--claude-permission-mode", default=ar.DEFAULT_PERMISSION_MODE, metavar="MODE",
        help="passed through to the runner (allowed: "
        f"{', '.join(ar.ALLOWED_PERMISSION_MODES)}; default {ar.DEFAULT_PERMISSION_MODE}).",
    )
    parser.add_argument(
        "--allow-claude-api-env", action="store_true",
        help="passed through to the runner: keep the Anthropic API-auth env vars "
        "in the Claude subprocess (default strips them for subscription auth).",
    )
    parser.add_argument(
        "--auto-commit", action="store_true",
        help="enable unattended local commits after a GREEN/PROCEED cycle. OFF by "
        "default. Re-runs verifiers, run_analysis.py, and git diff checks; refuses "
        "protected runtime/config/risk/live/order/broker/readiness/secret paths.",
    )
    parser.add_argument(
        "--auto-push", action="store_true",
        help="enable unattended pushing of a GREEN cycle's local commit. OFF by "
        "default (the daemon never pushes). Requires --auto-commit and --yes-push; "
        "the push is fast-forward-only, GREEN-only, committed-work-only, never force.",
    )
    parser.add_argument(
        "--yes-push", action="store_true",
        help="explicit confirmation required to actually enable --auto-push. "
        "--auto-push without --auto-commit and --yes-push fails closed.",
    )
    parser.add_argument(
        "--push-remote", default=ap.DEFAULT_REMOTE, metavar="REMOTE",
        help=f"git remote to push to when --auto-push is enabled (default "
        f"{ap.DEFAULT_REMOTE}).",
    )
    parser.add_argument(
        "--push-branch", default=None, metavar="BRANCH",
        help="branch to push when --auto-push is enabled (default: the current branch).",
    )
    parser.add_argument(
        "--allow-sensitive-push", action="store_true",
        help="override the GREEN-only push gate so commits touching non-GREEN paths "
        "(production/config/risk/live/order/broker/readiness/secret) are still "
        "pushed. Use deliberately; it bypasses a safety check.",
    )
    args = parser.parse_args(argv)

    return run_daemon(
        real_review=args.real_review,
        interval=args.interval,
        max_cycles=args.max_cycles,
        max_runtime=args.max_runtime,
        iterations_per_cycle=args.iterations_per_cycle,
        permission_mode=args.claude_permission_mode,
        claude_cmd=args.claude_cmd,
        allow_api_env=args.allow_claude_api_env,
        auto_commit=args.auto_commit,
        auto_push=args.auto_push,
        yes_push=args.yes_push,
        push_remote=args.push_remote,
        push_branch=args.push_branch,
        allow_sensitive_push=args.allow_sensitive_push,
    )


if __name__ == "__main__":
    raise SystemExit(main())
