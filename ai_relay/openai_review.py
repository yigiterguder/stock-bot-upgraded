"""
OpenAI review sender for the AI relay subsystem.

Claude Code remains the implementer. This script is the one-way handoff to the
external reviewer: it reads the already-produced local review packet
(``ai_relay/tasks/review_packet.md``) and asks OpenAI for a small, structured
review, which it writes to ``ai_relay/tasks/chatgpt_review.md``. After the
handoff the existing local safety guard (``ai_relay/safety_guard.py``) is run
over the produced review so a risky reply cannot pass silently.

Hard safety rules (mirror review_packet.py / api_bridge.py discipline):
  * No network and no API keys in --dry-run mode; the OpenAI SDK is imported
    lazily only when a real client is built, so the verifier exercises the full
    control flow with mocks and zero network.
  * Real mode requires OPENAI_API_KEY from the environment (nothing hardcoded).
  * Anthropic is never imported, called, or required, and its key is not read.
  * The ONLY input read is ai_relay/tasks/review_packet.md (fail-closed if it
    is missing or empty).
  * The ONLY file written is ai_relay/tasks/chatgpt_review.md (a gitignored
    runtime artifact).
  * The ONLY shell command this script may run is the existing local
    ``python ai_relay/safety_guard.py <review>``. Anything else fails closed.
  * It never runs git add / commit / push and never touches trading / strategy /
    risk / live / order / broker / account-mode / readiness config or runtime.
  * A pre-existing STOP.lock blocks the whole run (human approval required).

Run:  python ai_relay/openai_review.py --dry-run   (no key, no network)
      python ai_relay/openai_review.py              (real; needs OPENAI_API_KEY)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"
STOP_LOCK = BASE / "STOP.lock"
SAFETY_GUARD = BASE / "safety_guard.py"

PACKET = TASKS / "review_packet.md"              # the ONLY input read
REVIEW = TASKS / "chatgpt_review.md"             # the ONLY file written


# The small, explicit review contract sent to OpenAI. Keep this terse; the
# reviewer only judges, it never proposes trading/config/risk/live changes.
SYSTEM_MSG = (
    "You are an external code reviewer (OpenAI) for a live stock-trading bot. "
    "Claude Code is the implementer; you only review. Never propose changes to "
    "trading config, risk, live/account mode, order routing, broker, or "
    "readiness gates."
)

PROMPT_INSTRUCTIONS = (
    "Review the LOCAL review packet below and reply concisely with EXACTLY "
    "these five sections:\n"
    "1. Classification: one of GREEN / YELLOW / RED\n"
    "2. Safety concerns: short bullet list (or 'none')\n"
    "3. Local commit safe: yes / no\n"
    "4. Required escalation: what a human must approve (or 'none')\n"
    "5. Next action: one concise sentence\n"
)

# Canned reply used by --dry-run. Must NOT contain any pattern that
# ai_relay/safety_guard.py blocks, otherwise the post-handoff guard would
# (incorrectly) trip a STOP on a benign dry run.
_DRY_RUN_REVIEW = (
    "[dry-run] OpenAI review (no API call):\n"
    "1. Classification: GREEN\n"
    "2. Safety concerns: none; changes are limited to local ai_relay tooling "
    "and docs.\n"
    "3. Local commit safe: yes\n"
    "4. Required escalation: none\n"
    "5. Next action: proceed with the local commit of the AI relay files."
)


# --------------------------------------------------------------------------- #
# fail-closed helpers
# --------------------------------------------------------------------------- #
def fail_closed(reason: str) -> NoReturn:
    print(f"OPENAI-REVIEW FAIL-CLOSED: {reason}")
    raise SystemExit(2)


def ensure_not_stopped() -> None:
    """A pre-existing STOP.lock requires human approval; block the run."""
    if STOP_LOCK.exists():
        print(f"STOP.lock exists: {STOP_LOCK}")
        print("Human approval required. Delete STOP.lock only after review.")
        raise SystemExit(2)


def require_openai_key(dry_run: bool) -> None:
    """Real mode requires OPENAI_API_KEY. Anthropic is never required."""
    if dry_run:
        return
    if not os.environ.get("OPENAI_API_KEY"):
        fail_closed("Missing required env var: OPENAI_API_KEY")


# --------------------------------------------------------------------------- #
# input: read ONLY the local review packet (fail-closed when absent/empty)
# --------------------------------------------------------------------------- #
def read_packet() -> str:
    if not PACKET.exists() or not PACKET.is_file():
        fail_closed(
            f"Review packet not found: {PACKET}. Run review_packet.py first."
        )
    text = PACKET.read_text(encoding="utf-8")
    if not text.strip():
        fail_closed(f"Review packet is empty: {PACKET}")
    return text


def build_prompt(packet_text: str) -> str:
    return (
        PROMPT_INSTRUCTIONS
        + "\n--- BEGIN REVIEW PACKET ---\n"
        + packet_text
        + "\n--- END REVIEW PACKET ---\n"
    )


# --------------------------------------------------------------------------- #
# OpenAI client (official SDK, imported lazily / no network at import time)
# --------------------------------------------------------------------------- #
def build_openai_client() -> Any:
    try:
        import openai
    except ImportError:  # pragma: no cover - environment dependent
        fail_closed("openai SDK not installed (pip install openai)")

    return openai.OpenAI(api_key=os.environ["OPENAI_API_KEY"])


def call_openai(prompt: str, *, dry_run: bool, client: Any) -> str:
    if dry_run:
        return _DRY_RUN_REVIEW

    model = os.environ.get("AI_RELAY_OPENAI_MODEL", "gpt-4o-mini")
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_MSG},
            {"role": "user", "content": prompt},
        ],
    )
    return (resp.choices[0].message.content or "").strip()


# --------------------------------------------------------------------------- #
# output + post-handoff safety guard (the ONLY shell command permitted)
# --------------------------------------------------------------------------- #
def write_review(text: str) -> Path:
    TASKS.mkdir(parents=True, exist_ok=True)
    REVIEW.write_text(text, encoding="utf-8")
    return REVIEW


def _is_allowed(cmd: list[str]) -> bool:
    """Only ``python ai_relay/safety_guard.py <target>`` is permitted."""
    return (
        len(cmd) >= 2
        and Path(cmd[0]) == Path(sys.executable)
        and str(cmd[1]).endswith("safety_guard.py")
    )


def _raw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Thin indirection around subprocess.run so tests can record/replace it."""
    return subprocess.run(cmd, **kwargs)


def run_safety_guard(target: Path) -> int:
    """Run the existing local safety guard over ``target``; return its rc.

    The guard is read-only with respect to source; on a risky hit it writes
    ai_relay/STOP.lock and exits non-zero, which we surface to the caller.
    """
    cmd = [sys.executable, str(SAFETY_GUARD), str(target)]
    if not _is_allowed(cmd):
        fail_closed(f"Refusing to run disallowed command: {cmd}")

    cp = _raw_run(cmd, cwd=str(REPO_ROOT), text=True, capture_output=True)
    if cp.stdout:
        print(cp.stdout, end="" if cp.stdout.endswith("\n") else "\n")
    if cp.stderr:
        print(cp.stderr, end="" if cp.stderr.endswith("\n") else "\n")
    return cp.returncode


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #
def run_review(
    *,
    dry_run: bool = False,
    guard: bool = True,
    client: Optional[Any] = None,
) -> int:
    """Read the packet, ask OpenAI, write the review, then guard the output.

    Returns 0 on a clean run. Hard failures (missing packet, missing key,
    disallowed command, guard STOP) raise SystemExit with a non-zero code.
    """
    ensure_not_stopped()
    require_openai_key(dry_run)

    packet_text = read_packet()
    prompt = build_prompt(packet_text)

    if not dry_run:
        client = client or build_openai_client()

    review_text = call_openai(prompt, dry_run=dry_run, client=client)
    path = write_review(review_text)

    print("=" * 72)
    print(" AI RELAY OPENAI REVIEW")
    print(f"   mode:   {'DRY-RUN (no API call)' if dry_run else 'LIVE'}")
    print(f"   input:  {PACKET}")
    print(f"   output: {path}")
    print("=" * 72)

    if guard:
        rc = run_safety_guard(path)
        if rc != 0:
            fail_closed(
                f"safety guard flagged the OpenAI review (rc={rc}); "
                "review NOT accepted"
            )

    print(f"OpenAI review written: {path}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send the local review packet to OpenAI and write its review."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="prove the flow with no API key and no network",
    )
    parser.add_argument(
        "--no-guard",
        action="store_true",
        help="skip the post-handoff local safety guard (not recommended)",
    )
    args = parser.parse_args(argv)

    return run_review(dry_run=args.dry_run, guard=not args.no_guard)


if __name__ == "__main__":
    raise SystemExit(main())
