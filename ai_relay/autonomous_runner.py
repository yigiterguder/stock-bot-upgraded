"""
Bounded autonomous Claude-Code <-> OpenAI-review runner for the AI relay.

This is the actual automation step: it feeds the generated
``ai_relay/tasks/claude_next_prompt.md`` back into the Claude Code CLI
*non-interactively*, then re-evaluates the repo with the existing relay tooling,
and loops a small, hard-capped number of times — so the operator no longer has to
copy/paste Claude <-> ChatGPT messages by hand.

It is deliberately conservative:

  * **Capability-gated.** It first inspects ``claude --help`` and only proceeds if
    a non-interactive mode (``--print`` / ``--prompt`` / ``-p``) actually exists.
    If not, it fails closed and reports the missing capability — it never fakes
    automation.
  * **Bounded.** ``--max-iterations`` defaults to 1 and is hard-capped at
    ``MAX_ITER_CAP`` (a larger value is clamped, ``< 1`` fails closed); the loop
    can never run indefinitely.
  * **Cost-safe.** The relay review runs in DRY-RUN by default (no OpenAI credit).
    A real review requires the explicit ``--real-review`` flag, which is mapped to
    the relay pipeline's own ``--yes-real`` confirmation override (the existing
    REAL safety behaviour), so real spend is always explicit.
  * **Strict subprocess allowlist.** The ONLY commands it may run are: the Claude
    non-interactive command, the repo ``verify_*.py`` scripts, ``run_analysis.py``,
    the existing ``ai_relay`` pipeline/operator commands, and read-only
    ``git status``/``diff``/``log``. Anything else fails closed. It runs no
    arbitrary shell, and it never runs ``git add``/``commit``/``push`` itself
    (any commit is performed by Claude inside its own run, per the prompt).
  * **Fail-closed everywhere.** A dirty/unexpected git status, a present STOP.lock,
    a failed verifier or analysis, a missing/empty next prompt, a missing Claude
    CLI, or an unsupported non-interactive mode all stop the run with a non-zero
    exit. A YELLOW/HOLD verdict stops and asks the operator; a RED/ESCALATE
    verdict or a STOP.lock is a hard stop.
  * It never calls the Anthropic API and reads no Anthropic key (the Claude Code
    CLI uses your Claude Code Pro session, not the API), prints no secrets, never
    pushes, and changes no trading / config / risk / order / broker / live /
    account / readiness behaviour.

Run:  python ai_relay/autonomous_runner.py                       (DRY-RUN, 1 iter)
      python ai_relay/autonomous_runner.py --max-iterations 3    (DRY-RUN, up to 3)
      python ai_relay/autonomous_runner.py --real-review         (billed relay review)
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"

NEXT_PROMPT = TASKS / "claude_next_prompt.md"    # the only relay file read here
STOP_LOCK = BASE / "STOP.lock"
PIPELINE = BASE / "relay_pipeline.py"
OPERATOR = BASE / "relay_operator.py"
RUN_ANALYSIS = "run_analysis.py"

# The Claude Code CLI binary. Overridable for unusual installs, but never an
# arbitrary command: only its --help and non-interactive modes are allowlisted.
CLAUDE_BIN = os.environ.get("AI_RELAY_CLAUDE_BIN", "claude")
NONINTERACTIVE_FLAGS = ("--print", "--prompt", "-p")

MAX_ITER_CAP = 3
DEFAULT_ITERATIONS = 1

# Only this pipeline flag may ever be appended (the explicit billed override).
ALLOWED_PIPELINE_FLAGS = {"--yes-real"}
# Only this operator subcommand is used.
ALLOWED_OPERATOR_ARGS = ["show-next"]


def fail_closed(reason: str) -> NoReturn:
    print(f"AUTONOMOUS-RUNNER FAIL-CLOSED: {reason}")
    raise SystemExit(2)


# --------------------------------------------------------------------------- #
# strict subprocess allowlist
# --------------------------------------------------------------------------- #
def _is_python(exe: str) -> bool:
    return exe == sys.executable or os.path.basename(exe).lower().startswith("python")


def _is_root_script(name: str) -> bool:
    if "/" in name or "\\" in name or ".." in name:
        return False
    return name == RUN_ANALYSIS or (name.startswith("verify_") and name.endswith(".py"))


def _is_ai_relay_call(cmd: list[str]) -> bool:
    if len(cmd) < 2:
        return False
    script = cmd[1]
    if script == str(PIPELINE):
        return all(arg in ALLOWED_PIPELINE_FLAGS for arg in cmd[2:])
    if script == str(OPERATOR):
        return cmd[2:] == ALLOWED_OPERATOR_ARGS
    return False


def _is_claude(cmd: list[str]) -> bool:
    if not cmd or cmd[0] != CLAUDE_BIN:
        return False
    if cmd[1:] == ["--help"]:
        return True
    return len(cmd) >= 2 and cmd[1] in NONINTERACTIVE_FLAGS


def _is_git_readonly(cmd: list[str]) -> bool:
    return len(cmd) >= 2 and cmd[0] == "git" and cmd[1] in {"status", "diff", "log"}


def _is_allowed(cmd: list[str]) -> bool:
    if _is_claude(cmd):
        return True
    if _is_git_readonly(cmd):
        return True
    if cmd and _is_python(cmd[0]) and len(cmd) >= 2:
        if _is_ai_relay_call(cmd):
            return True
        if _is_root_script(cmd[1]) and len(cmd) == 2:
            return True
    return False


def _raw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Thin indirection around subprocess.run so tests can record/replace it."""
    return subprocess.run(cmd, **kwargs)


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run an allowlisted command from the repo root, capturing text output."""
    if not _is_allowed(cmd):
        fail_closed(f"refusing to run disallowed command: {cmd[0] if cmd else cmd!r}")
    try:
        return _raw_run(
            cmd,
            cwd=str(REPO_ROOT),
            text=True,
            capture_output=True,
            env=os.environ.copy(),
        )
    except FileNotFoundError:
        fail_closed(f"command not found: {cmd[0]}")


# --------------------------------------------------------------------------- #
# Claude Code non-interactive capability detection
# --------------------------------------------------------------------------- #
def _noninteractive_flag(help_text: str) -> Optional[str]:
    low = help_text.lower()
    if "--print" in low:
        return "--print"
    if "--prompt" in low:
        return "--prompt"
    if re.search(r"(^|\s)-p(\s|,|$)", low):
        return "-p"
    return None


def detect_claude_noninteractive() -> str:
    """Return a supported non-interactive flag, or fail closed (never fake it)."""
    cp = _run([CLAUDE_BIN, "--help"])
    if cp.returncode != 0:
        fail_closed("`claude --help` failed; Claude Code CLI unavailable")
    flag = _noninteractive_flag(cp.stdout or "")
    if flag is None:
        fail_closed(
            "Claude Code CLI exposes no supported non-interactive mode "
            "(no --print/--prompt/-p in --help); refusing to fake automation"
        )
    print(f"Claude Code non-interactive mode detected: {flag}")
    return flag


# --------------------------------------------------------------------------- #
# per-step actions (all via the allowlist)
# --------------------------------------------------------------------------- #
def ensure_no_stop_lock() -> None:
    if STOP_LOCK.exists():
        fail_closed("STOP.lock present — hard stop; human approval required")


def ensure_clean_git() -> None:
    cp = _run(["git", "status", "--short"])
    if cp.returncode != 0:
        fail_closed("`git status` failed")
    dirty = (cp.stdout or "").strip()
    if dirty:
        fail_closed("unexpected dirty git status before iteration:\n" + dirty)


def read_next_prompt() -> str:
    if not (NEXT_PROMPT.exists() and NEXT_PROMPT.is_file()):
        fail_closed("claude_next_prompt.md missing; run the relay pipeline first")
    text = NEXT_PROMPT.read_text(encoding="utf-8")
    if not text.strip():
        fail_closed("claude_next_prompt.md is empty")
    return text


def run_claude(flag: str, prompt: str) -> None:
    cp = _run([CLAUDE_BIN, flag, prompt])
    if cp.returncode != 0:
        fail_closed(f"Claude Code non-interactive run failed (rc={cp.returncode})")


def discover_verifiers() -> list[Path]:
    return sorted(REPO_ROOT.glob("verify_*.py"))


def run_all_verifiers() -> None:
    for path in discover_verifiers():
        cp = _run([sys.executable, path.name])
        if cp.returncode != 0:
            fail_closed(f"verifier failed: {path.name} (rc={cp.returncode})")


def run_run_analysis() -> None:
    cp = _run([sys.executable, RUN_ANALYSIS])
    if cp.returncode != 0:
        fail_closed(f"run_analysis.py failed (rc={cp.returncode})")


def run_relay_pipeline(*, real_review: bool) -> None:
    cmd = [sys.executable, str(PIPELINE)]
    if real_review:
        cmd.append("--yes-real")          # explicit billed override; preserves guard
    cp = _run(cmd)
    if cp.returncode != 0:
        fail_closed(f"relay pipeline failed (rc={cp.returncode})")


def run_show_next() -> str:
    cp = _run([sys.executable, str(OPERATOR), *ALLOWED_OPERATOR_ARGS])
    if cp.returncode != 0:
        fail_closed("relay_operator show-next failed (next prompt missing?)")
    return cp.stdout or ""


# --------------------------------------------------------------------------- #
# verdict classification (fail-closed)
# --------------------------------------------------------------------------- #
GREEN, YELLOW, RED = "GREEN", "YELLOW", "RED"

_RED_MARKERS = (
    "hard stop", "do not continue automatically",
    "recommended action: escalate", "relay verdict: red", "relay verdict: unknown",
)
_YELLOW_MARKERS = (
    "stop and ask", "recommended action: hold", "relay verdict: yellow",
)


def classify_next(text: str) -> str:
    low = text.lower()
    if any(m in low for m in _RED_MARKERS):
        return RED
    if any(m in low for m in _YELLOW_MARKERS):
        return YELLOW
    if "relay verdict: green" in low and "proceed" in low:
        return GREEN
    return RED  # anything unrecognised is a fail-closed hard stop


# --------------------------------------------------------------------------- #
# iteration bound
# --------------------------------------------------------------------------- #
def effective_iterations(requested: int) -> int:
    if requested < 1:
        fail_closed("--max-iterations must be >= 1")
    if requested > MAX_ITER_CAP:
        print(f"--max-iterations {requested} exceeds hard cap {MAX_ITER_CAP}; "
              f"clamping to {MAX_ITER_CAP}.")
        return MAX_ITER_CAP
    return requested


# --------------------------------------------------------------------------- #
# the bounded autonomous loop
# --------------------------------------------------------------------------- #
def run_autonomous(*, real_review: bool = False, max_iterations: int = DEFAULT_ITERATIONS) -> int:
    total = effective_iterations(max_iterations)
    flag = detect_claude_noninteractive()

    print("=" * 72)
    print(f" AI RELAY AUTONOMOUS RUNNER — review mode: "
          f"{'REAL (billed)' if real_review else 'DRY-RUN'}  (max {total} iteration(s))")
    print("=" * 72)

    for i in range(1, total + 1):
        print(f"\n--- iteration {i}/{total} ---")

        # pre-checks
        ensure_no_stop_lock()
        ensure_clean_git()

        # feed the current next prompt to Claude Code non-interactively
        prompt = read_next_prompt()
        print(f"[iter {i}] feeding next prompt to Claude Code ({flag})...")
        run_claude(flag, prompt)

        # re-evaluate the repo with the existing tooling
        print(f"[iter {i}] running verifiers, analysis, relay pipeline, show-next...")
        run_all_verifiers()
        run_run_analysis()
        run_relay_pipeline(real_review=real_review)
        run_show_next()

        # a guard may have tripped during the pipeline
        if STOP_LOCK.exists():
            print(f"[iter {i}] STOP.lock present after pipeline — HARD STOP.")
            return 2

        verdict = classify_next(read_next_prompt())
        if verdict == RED:
            print(f"[iter {i}] verdict RED/ESCALATE — HARD STOP; do not continue.")
            return 2
        if verdict == YELLOW:
            print(f"[iter {i}] verdict YELLOW/HOLD — STOP and ASK the operator before continuing.")
            return 2

        print(f"[iter {i}] verdict GREEN/PROCEED.")

    print(f"\nAutonomous run finished: {total} iteration(s), all GREEN/PROCEED. "
          "No push performed.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bounded autonomous Claude-Code <-> OpenAI-review runner. Feeds the "
        "relay next prompt to Claude Code non-interactively and loops (hard-capped). "
        "DRY-RUN review by default; --real-review for an explicit billed review."
    )
    parser.add_argument(
        "--real-review", action="store_true",
        help="run the relay review for real (billed OpenAI; maps to the pipeline's "
        "--yes-real explicit confirmation). Default is a free DRY-RUN review.",
    )
    parser.add_argument(
        "--max-iterations", type=int, default=DEFAULT_ITERATIONS,
        help=f"iterations to run (default {DEFAULT_ITERATIONS}, hard cap {MAX_ITER_CAP})",
    )
    args = parser.parse_args(argv)

    return run_autonomous(real_review=args.real_review, max_iterations=args.max_iterations)


if __name__ == "__main__":
    raise SystemExit(main())
