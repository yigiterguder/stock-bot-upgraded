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
  * it sleeps a configurable interval between cycles.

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
  * **Never pushes, never edits the repo itself, never calls a model directly.**
    The daemon reads only whether ``STOP.lock`` exists and sleeps; all repo work,
    git, Claude, verifiers, analysis and the relay pipeline happen inside the
    unchanged runner. It uses no network, reads no API keys, and changes no
    trading / config / risk / order / broker / live / account / readiness
    behaviour.

Because the runner's no-op guard fails closed when Claude makes no change, the
daemon naturally **stops when there is nothing left to do** (an exhausted work
queue produces a no-op cycle -> non-zero -> stop). That is intentional: a
"finished" daemon stops and asks for a human rather than spinning.

Run:  python ai_relay/relay_daemon.py                       (DRY-RUN, default bounds)
      python ai_relay/relay_daemon.py --max-cycles 10 --interval 120
      python ai_relay/relay_daemon.py --max-runtime 1800     (stop after 30 min)
      python ai_relay/relay_daemon.py --real-review          (billed; per-cycle review)
      python ai_relay/relay_daemon.py --claude-cmd claude.cmd
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Callable, NoReturn, Optional, Sequence

BASE = Path(__file__).resolve().parent          # .../ai_relay
import sys
sys.path.insert(0, str(BASE))
import autonomous_runner as ar  # noqa: E402  (delegate target; do not duplicate it)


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
    runner: Callable[[list[str]], object] = ar.main,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    is_stopped: Callable[[], bool] = stop_lock_present,
) -> int:
    """Run the autonomous runner cycle-after-cycle, fail-closed, bounded.

    Returns 0 only when the daemon stops cleanly (the cycle or runtime budget was
    reached and every cycle ran GREEN). Any non-zero runner result, or a STOP.lock
    seen before a cycle, stops the daemon with a non-zero return.
    """
    total_cycles = effective_cycles(max_cycles)
    interval = validate_interval(interval)
    max_runtime = validate_max_runtime(max_runtime)

    argv = build_runner_argv(
        real_review=real_review,
        iterations_per_cycle=iterations_per_cycle,
        permission_mode=permission_mode,
        claude_cmd=claude_cmd,
        allow_api_env=allow_api_env,
    )

    print("=" * 72)
    print(f" AI RELAY DAEMON — review mode: "
          f"{'REAL (billed)' if real_review else 'DRY-RUN'}")
    print(f" cycles: up to {total_cycles} | interval: {interval}s | "
          f"runtime budget: {('%ds' % max_runtime) if max_runtime else 'disabled'}")
    print(f" runner argv per cycle: autonomous_runner {' '.join(argv)}")
    print("=" * 72)

    start = clock()
    for cycle in range(1, total_cycles + 1):
        # Wall-clock budget is checked BEFORE starting a cycle, so we never begin
        # a (possibly billed) cycle once the budget is spent.
        if max_runtime and (clock() - start) >= max_runtime:
            print(f"\nRuntime budget of {max_runtime:.0f}s reached before cycle "
                  f"{cycle}; stopping cleanly. No push performed.")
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

        if cycle < total_cycles and interval:
            # Don't sleep past the runtime budget.
            if max_runtime and (clock() - start) + interval >= max_runtime:
                print(f"[daemon] next interval would exceed the runtime budget; "
                      "stopping cleanly. No push performed.")
                return 0
            print(f"[daemon] sleeping {interval}s before the next cycle...")
            sleep(interval)

    print(f"\nDaemon finished: {total_cycles} cycle(s), all GREEN/PROCEED. "
          "No push performed.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bounded daemon supervisor that runs the AI relay autonomous "
        "runner cycle-after-cycle, unattended, fail-closed. DRY-RUN review by "
        "default; --real-review is the only billed path (passed through to the "
        "runner). It never pushes and changes no trading behaviour."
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
    )


if __name__ == "__main__":
    raise SystemExit(main())
