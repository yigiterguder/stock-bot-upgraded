"""
AI-to-AI relay bridge (API based).

Claude and OpenAI exchange messages automatically through this local script.
After every model response the existing safety pipeline
(``ai_relay/orchestrator.py`` -> ``ai_relay/safety_guard.py``) is run. If it
detects a risky change it creates ``ai_relay/STOP.lock`` and shows the existing
desktop popup; this bridge then halts immediately and never forwards the
message to the other model.

Hard safety rules enforced here:
  * API keys come from the environment only (OPENAI_API_KEY / ANTHROPIC_API_KEY).
    Nothing is hardcoded.
  * The only shell commands this bridge may run are ``git diff`` and
    ``python ai_relay/orchestrator.py``. Any other command fails closed.
  * It never runs ``git add`` / ``git commit`` / ``git push`` and never touches
    trading / strategy / risk / live config.
  * Any subprocess failure stops the run fail-closed.
  * A pre-existing STOP.lock blocks the whole run (human approval required).

This module is import-safe: the OpenAI / Anthropic SDKs are imported lazily
only when a real API client is built, so the verifier can exercise the full
control flow with mocks and no network.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, NoReturn, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"
STOP_LOCK = BASE / "STOP.lock"
ORCHESTRATOR = BASE / "orchestrator.py"

CLAUDE_OUTPUT = TASKS / "claude_output.md"
CHATGPT_REVIEW = TASKS / "chatgpt_review.md"
GIT_DIFF = TASKS / "git_diff.txt"

DEFAULT_MAX_ROUNDS = 3
DEFAULT_SEED = (
    "Review the current code diff for safety and summarize the changes. "
    "Do not alter any trading configuration."
)

# Safe canned text used in dry-run mode. Must never contain a pattern that the
# safety guard blocks, otherwise dry-run flow would (incorrectly) trip a STOP.
_DRY_RUN_CLAUDE = (
    "[dry-run] Claude: reviewed the diff. No changes to trading logic or "
    "configuration. Safe to proceed."
)
_DRY_RUN_OPENAI = (
    "[dry-run] ChatGPT: agree with Claude's summary. No objections and no "
    "config edits suggested."
)


# --------------------------------------------------------------------------- #
# fail-closed helpers
# --------------------------------------------------------------------------- #
def fail_closed(reason: str) -> NoReturn:
    """Print the reason and abort with a non-zero exit code."""
    print(f"BRIDGE FAIL-CLOSED: {reason}")
    raise SystemExit(2)


def ensure_not_stopped() -> None:
    """A pre-existing STOP.lock requires human approval; block the run."""
    if STOP_LOCK.exists():
        print(f"STOP.lock exists: {STOP_LOCK}")
        print("Human approval required. Delete STOP.lock only after review.")
        raise SystemExit(2)


def require_env(dry_run: bool) -> None:
    """
    Both API keys must be present (from the environment) for a real run.
    Dry-run never calls APIs, so it does not require keys.
    """
    if dry_run:
        return

    missing = [
        name
        for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")
        if not os.environ.get(name)
    ]
    if missing:
        fail_closed(f"Missing required env var(s): {', '.join(missing)}")


# --------------------------------------------------------------------------- #
# subprocess discipline: only `git diff` and `python ai_relay/orchestrator.py`
# --------------------------------------------------------------------------- #
def _is_allowed(cmd: list[str]) -> bool:
    if not cmd:
        return False

    # git diff (no mutating subcommands)
    if len(cmd) >= 2 and cmd[0] == "git" and cmd[1] == "diff":
        return True

    # python ai_relay/orchestrator.py
    if (
        len(cmd) >= 2
        and Path(cmd[0]) == Path(sys.executable)
        and str(cmd[-1]).endswith("orchestrator.py")
    ):
        return True

    return False


def _raw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Thin indirection around subprocess.run so tests can record/replace it."""
    return subprocess.run(cmd, **kwargs)


def _run_subprocess(cmd: list[str], *, capture: bool) -> subprocess.CompletedProcess:
    """Run a command only if it is on the explicit allowlist, else fail closed."""
    if not _is_allowed(cmd):
        fail_closed(f"Refusing to run disallowed command: {cmd}")

    return _raw_run(
        cmd,
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=capture,
        env=os.environ.copy(),
    )


def run_git_diff() -> str:
    """Capture `git diff` and write it to ai_relay/tasks/git_diff.txt."""
    cp = _run_subprocess(["git", "diff"], capture=True)
    if cp.returncode != 0:
        fail_closed(f"`git diff` failed (rc={cp.returncode}): {cp.stderr}")

    diff_text = cp.stdout or ""
    TASKS.mkdir(parents=True, exist_ok=True)
    GIT_DIFF.write_text(diff_text, encoding="utf-8")
    return diff_text


def run_orchestrator() -> int:
    """
    Run the existing safety orchestrator over the task files. Returns its exit
    code (0 = safe). Any failure to even launch it is fail-closed.
    """
    cp = _run_subprocess([sys.executable, str(ORCHESTRATOR)], capture=True)
    if cp.stdout:
        print(cp.stdout, end="" if cp.stdout.endswith("\n") else "\n")
    if cp.stderr:
        print(cp.stderr, end="" if cp.stderr.endswith("\n") else "\n")
    return cp.returncode


# --------------------------------------------------------------------------- #
# model clients (official SDKs, imported lazily / no network at import time)
# --------------------------------------------------------------------------- #
def build_anthropic_client() -> Any:
    try:
        import anthropic
    except ImportError:  # pragma: no cover - environment dependent
        fail_closed("anthropic SDK not installed (pip install anthropic)")

    return anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])


def build_openai_client() -> Any:
    try:
        import openai
    except ImportError:  # pragma: no cover - environment dependent
        fail_closed("openai SDK not installed (pip install openai)")

    return openai.OpenAI(api_key=os.environ["OPENAI_API_KEY"])


def call_claude(prompt: str, *, dry_run: bool, client: Any) -> str:
    if dry_run:
        return _DRY_RUN_CLAUDE

    model = os.environ.get("AI_RELAY_CLAUDE_MODEL", "claude-opus-4-8")
    msg = client.messages.create(
        model=model,
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt}],
    )
    parts = [
        getattr(block, "text", "")
        for block in msg.content
        if getattr(block, "type", None) == "text"
    ]
    return "".join(parts).strip()


def call_openai(prompt: str, *, dry_run: bool, client: Any) -> str:
    if dry_run:
        return _DRY_RUN_OPENAI

    model = os.environ.get("AI_RELAY_OPENAI_MODEL", "gpt-4o-mini")
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
    )
    return (resp.choices[0].message.content or "").strip()


# --------------------------------------------------------------------------- #
# orchestrated relay loop
# --------------------------------------------------------------------------- #
def _guard(round_no: int, source: str, destination: str) -> bool:
    """
    Run the safety pipeline after a model response. Returns True only if it is
    safe to forward the message to ``destination``.
    """
    print(f"[ROUND {round_no}] {source} -> {destination}: running safety guard...")
    rc = run_orchestrator()
    if rc == 0:
        print(f"[ROUND {round_no}] guard PASS  ({source} -> {destination})")
        return True

    print(
        f"[ROUND {round_no}] guard STOP  ({source} -> {destination}) "
        f"- halting, message NOT delivered (orchestrator rc={rc})"
    )
    return False


def _reset_task_files() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    for path in (CLAUDE_OUTPUT, CHATGPT_REVIEW, GIT_DIFF):
        path.write_text("", encoding="utf-8")


def run_bridge(
    *,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    dry_run: bool = False,
    seed: str = DEFAULT_SEED,
    anthropic_client: Optional[Any] = None,
    openai_client: Optional[Any] = None,
) -> int:
    """
    Drive the Claude <-> OpenAI exchange for up to ``max_rounds`` rounds.

    Returns 0 on a clean finish (max rounds reached with no safety stop), or 2
    if the safety guard halted the exchange. Hard failures raise SystemExit.
    """
    ensure_not_stopped()
    require_env(dry_run)

    if not dry_run:
        anthropic_client = anthropic_client or build_anthropic_client()
        openai_client = openai_client or build_openai_client()

    _reset_task_files()

    print("=" * 72)
    print(" AI RELAY API BRIDGE")
    print(f"   mode:        {'DRY-RUN (no API calls)' if dry_run else 'LIVE'}")
    print(f"   max_rounds:  {max_rounds}")
    print("=" * 72)

    message = seed

    for round_no in range(1, max_rounds + 1):
        # ---- Claude turn ------------------------------------------------- #
        print(f"\n[ROUND {round_no}] source=Claude  destination=OpenAI")
        claude_text = call_claude(message, dry_run=dry_run, client=anthropic_client)
        CLAUDE_OUTPUT.write_text(claude_text, encoding="utf-8")
        run_git_diff()
        if not _guard(round_no, "Claude", "OpenAI"):
            return 2  # do NOT forward to OpenAI

        # ---- OpenAI turn ------------------------------------------------- #
        print(f"\n[ROUND {round_no}] source=OpenAI  destination=Claude")
        review_text = call_openai(claude_text, dry_run=dry_run, client=openai_client)
        CHATGPT_REVIEW.write_text(review_text, encoding="utf-8")
        run_git_diff()
        if not _guard(round_no, "OpenAI", "Claude"):
            return 2  # do NOT forward back to Claude

        message = review_text

    print(f"\nBridge finished: max_rounds ({max_rounds}) reached, no safety stop.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="AI-to-AI relay bridge (API based)")
    parser.add_argument(
        "--max-rounds",
        type=int,
        default=DEFAULT_MAX_ROUNDS,
        help=f"maximum relay rounds (default {DEFAULT_MAX_ROUNDS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="prove the flow without calling any API",
    )
    parser.add_argument(
        "--seed",
        default=DEFAULT_SEED,
        help="seed prompt sent to Claude in round 1",
    )
    args = parser.parse_args(argv)

    if args.max_rounds < 1:
        fail_closed("--max-rounds must be >= 1")

    return run_bridge(
        max_rounds=args.max_rounds,
        dry_run=args.dry_run,
        seed=args.seed,
    )


if __name__ == "__main__":
    raise SystemExit(main())
