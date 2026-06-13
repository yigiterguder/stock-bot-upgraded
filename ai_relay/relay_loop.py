"""
Bounded local relay loop helper for the AI relay subsystem.

Runs the existing relay pipeline a small, hard-capped number of times and, after
each successful run, surfaces the generated Claude next-action prompt in a
copy-ready block. It is a thin, bounded driver: it adds no pipeline/parsing logic
of its own and never runs forever.

Safety model:
  * Default is DRY-RUN. A real OpenAI call happens only when --real/--yes-real is
    passed, and the existing relay_pipeline confirmation guard (type REAL, or
    --yes-real) is delegated to unchanged — this helper never bypasses it.
  * It delegates to relay_pipeline.run_pipeline via a direct function call (no
    shell, no subprocess). It calls neither OpenAI nor Anthropic directly,
    reads no API keys, and uses no network of its own.
  * Iterations are hard-capped (MAX_ITER_CAP); a larger request is clamped, a
    smaller-than-1 request fails closed. The loop therefore can never run
    indefinitely.
  * It only READS ai_relay/tasks/claude_next_prompt.md (written by the pipeline)
    and PRINTS it. It writes/edits/deletes nothing itself, runs no Claude Code
    commands, and never pushes.
  * It changes no trading / config / risk / order / broker / live / account /
    readiness behaviour.

Stop conditions (each returns a non-zero exit, fail-closed):
  * the pipeline run is not OK
  * claude_next_prompt.md is missing or empty
  * the next prompt is not an explicit GREEN/PROCEED "continue" prompt (i.e. it
    is HOLD/YELLOW, ESCALATE/RED, or carries hard-stop language)

Run:  python ai_relay/relay_loop.py                       (default DRY-RUN, 1 iter)
      python ai_relay/relay_loop.py --max-iterations 3    (DRY-RUN, up to 3)
      python ai_relay/relay_loop.py --real                (billed; prompts for REAL)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

BASE = Path(__file__).resolve().parent          # .../ai_relay
sys.path.insert(0, str(BASE))
import relay_pipeline as pl  # noqa: E402  (delegate target; do not duplicate it)


TASKS = pl.TASKS
NEXT_PROMPT = pl.cnp.PROMPT                       # the only file this helper reads

MAX_ITER_CAP = 3                                 # hard cap; the loop can never exceed this
DEFAULT_ITERATIONS = 1

# Markers that force the loop to stop (fail-closed). Anything that is not an
# explicit GREEN/PROCEED continue-prompt stops the loop.
_STOP_MARKERS = (
    "hard stop",
    "stop and ask",
    "do not continue automatically",
    "recommended action: hold",
    "recommended action: escalate",
    "relay verdict: yellow",
    "relay verdict: red",
    "relay verdict: unknown",
)


def fail_closed(reason: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"RELAY-LOOP FAIL-CLOSED: {reason}")
    raise SystemExit(2)


# --------------------------------------------------------------------------- #
# next-prompt classification (read-only string check; fail-closed)
# --------------------------------------------------------------------------- #
def is_continue_prompt(text: str) -> bool:
    """True only for an explicit GREEN/PROCEED continue-prompt.

    Fail-closed: any stop marker, or the absence of an explicit GREEN + PROCEED,
    means "do not continue".
    """
    low = text.lower()
    if any(marker in low for marker in _STOP_MARKERS):
        return False
    return "relay verdict: green" in low and "proceed" in low


def _read_next_prompt() -> Optional[str]:
    if not (NEXT_PROMPT.exists() and NEXT_PROMPT.is_file()):
        return None
    return NEXT_PROMPT.read_text(encoding="utf-8")


def _print_copy_ready(text: str, *, index: int, total: int) -> None:
    bar = "=" * 72
    print(bar)
    print(f" COPY-READY CLAUDE CODE PROMPT  (iteration {index}/{total})")
    print(bar)
    print(text.rstrip("\n"))
    print(bar)


# --------------------------------------------------------------------------- #
# iteration bound
# --------------------------------------------------------------------------- #
def effective_iterations(requested: int) -> int:
    if requested < 1:
        fail_closed("--max-iterations must be >= 1")
    if requested > MAX_ITER_CAP:
        print(f"--max-iterations {requested} exceeds the hard cap "
              f"{MAX_ITER_CAP}; clamping to {MAX_ITER_CAP}.")
        return MAX_ITER_CAP
    return requested


# --------------------------------------------------------------------------- #
# loop
# --------------------------------------------------------------------------- #
def run_loop(*, dry_run: bool, yes_real: bool, max_iterations: int) -> int:
    """Run the pipeline up to (capped) max_iterations times, surfacing prompts.

    Returns 0 only if every iteration ran cleanly and produced a GREEN/PROCEED
    continue-prompt; otherwise stops and returns non-zero (fail-closed).
    """
    total = effective_iterations(max_iterations)

    # Delegate the REAL-mode confirmation to the pipeline guard (unchanged).
    if not dry_run:
        pl.require_real_confirmation(yes_real=yes_real)
        print(f"REAL mode: each of the {total} iteration(s) is a BILLED OpenAI call.")

    print("=" * 72)
    print(f" AI RELAY LOOP — {'DRY-RUN' if dry_run else 'REAL'}  (max {total} iteration(s))")
    print("=" * 72)

    for i in range(1, total + 1):
        result = pl.run_pipeline(dry_run=dry_run)
        if not result.ok:
            fail_closed(f"pipeline run failed on iteration {i}; stopping loop")

        text = _read_next_prompt()
        if text is None:
            fail_closed(f"claude_next_prompt.md missing after iteration {i}")
        if not text.strip():
            fail_closed(f"claude_next_prompt.md empty after iteration {i}")

        if not is_continue_prompt(text):
            print(f"\n[iteration {i}] next prompt is NOT a GREEN/PROCEED continue-prompt "
                  "(HOLD/ESCALATE/hard-stop) — stopping the loop.")
            _print_copy_ready(text, index=i, total=total)
            return 2

        _print_copy_ready(text, index=i, total=total)

    print(f"\nLoop finished: {total} iteration(s) completed, all GREEN/PROCEED.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bounded driver that runs the AI relay pipeline and surfaces the "
        "Claude next prompt. Defaults to a free DRY-RUN; --real/--yes-real delegate "
        "to the pipeline's confirmation guard."
    )
    parser.add_argument(
        "--real", action="store_true",
        help="real OpenAI review per iteration (billed; prompts to type REAL)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="explicit dry-run (the default): no API key, no network",
    )
    parser.add_argument(
        "--yes-real", action="store_true",
        help="skip the REAL prompt and proceed BILLED (explicit; implies --real)",
    )
    parser.add_argument(
        "--max-iterations", type=int, default=DEFAULT_ITERATIONS,
        help=f"iterations to run (default {DEFAULT_ITERATIONS}, hard cap {MAX_ITER_CAP})",
    )
    args = parser.parse_args(argv)

    real = args.real or args.yes_real
    if real and args.dry_run:
        fail_closed("--real/--yes-real and --dry-run are mutually exclusive; pass at most one")
    dry_run = not real

    return run_loop(dry_run=dry_run, yes_real=args.yes_real, max_iterations=args.max_iterations)


if __name__ == "__main__":
    raise SystemExit(main())
