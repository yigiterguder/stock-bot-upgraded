"""
Read-only operator helper for the AI relay subsystem.

A tiny local CLI to inspect what the relay produced, without running any model
call and without mutating anything. It is strictly read-only:

  * It calls neither OpenAI nor Anthropic, reads no API keys, and uses no network.
  * It executes no shell commands and imports no model SDK, networking, or
    process-spawning module.
  * It writes, creates, or deletes NO files (in particular it never touches
    STOP.lock — clearing that remains a deliberate, separate, human step).
  * It changes no trading / strategy / risk / order / broker / live /
    account-mode / readiness config or runtime.

Commands:
  status        show whether STOP.lock exists, which task files exist, and the
                latest relay_pipeline_status.md (if present)
  show-next     print ai_relay/tasks/claude_next_prompt.md     (fail-closed if missing)
  show-review   print ai_relay/tasks/chatgpt_review.md          (fail-closed if missing)
  show-packet   print ai_relay/tasks/review_packet.md           (fail-closed if missing)
  show-action   print ai_relay/tasks/relay_action_summary.md    (fail-closed if missing)
  show-pipeline print ai_relay/tasks/relay_pipeline_status.md   (fail-closed if missing)
  show-release  print ai_relay/tasks/release_report.md           (fail-closed if missing)

Run:  python ai_relay/relay_operator.py status
      python ai_relay/relay_operator.py show-next
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import NoReturn, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
TASKS = BASE / "tasks"
STOP_LOCK = BASE / "STOP.lock"

PACKET = TASKS / "review_packet.md"
REVIEW = TASKS / "chatgpt_review.md"
ACTION_SUMMARY = TASKS / "relay_action_summary.md"
PIPELINE_STATUS = TASKS / "relay_pipeline_status.md"
NEXT_PROMPT = TASKS / "claude_next_prompt.md"
VERIFIER_SUMMARY = TASKS / "verifier_summary.md"
RELEASE_REPORT = TASKS / "release_report.md"

# Task files reported by `status`, in pipeline order.
_KEY_TASK_FILES = [
    ("verifier_summary.md", VERIFIER_SUMMARY),
    ("review_packet.md", PACKET),
    ("chatgpt_review.md", REVIEW),
    ("relay_action_summary.md", ACTION_SUMMARY),
    ("relay_pipeline_status.md", PIPELINE_STATUS),
    ("claude_next_prompt.md", NEXT_PROMPT),
]


def fail_closed(reason: str) -> NoReturn:
    print(f"RELAY-OPERATOR FAIL-CLOSED: {reason}")
    raise SystemExit(2)


# --------------------------------------------------------------------------- #
# read-only helpers
# --------------------------------------------------------------------------- #
def _exists(path: Path) -> bool:
    return path.exists() and path.is_file()


def _read(path: Path) -> str:
    """Read a file's text. Caller guarantees existence; purely read-only."""
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_status() -> int:
    print("=" * 72)
    print(" AI RELAY — OPERATOR STATUS (read-only)")
    print("=" * 72)

    if STOP_LOCK.exists():
        print("STOP.lock: PRESENT — relay is halted; human review required.")
    else:
        print("STOP.lock: absent")

    print("")
    print("Task files:")
    for label, path in _KEY_TASK_FILES:
        print(f"  [{'present' if _exists(path) else 'missing'}] {label}")

    print("")
    if _exists(PIPELINE_STATUS):
        print(f"Latest relay_pipeline_status.md ({PIPELINE_STATUS}):")
        print("-" * 72)
        print(_read(PIPELINE_STATUS).rstrip("\n"))
        print("-" * 72)
    else:
        print("Latest relay_pipeline_status.md: (not present — run the pipeline first)")

    return 0


def show_file(path: Path, label: str) -> int:
    if not _exists(path):
        fail_closed(f"{label} not found: {path}")
    text = _read(path)
    print(f"# {label}: {path}")
    print(text if text.strip() else "(file is empty)")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only inspector for AI relay outputs "
        "(no model calls, no network, no file changes)."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="show STOP.lock, task-file presence, and pipeline status")
    sub.add_parser("show-next", help="print ai_relay/tasks/claude_next_prompt.md")
    sub.add_parser("show-review", help="print ai_relay/tasks/chatgpt_review.md")
    sub.add_parser("show-packet", help="print ai_relay/tasks/review_packet.md")
    sub.add_parser("show-action", help="print ai_relay/tasks/relay_action_summary.md")
    sub.add_parser("show-pipeline", help="print ai_relay/tasks/relay_pipeline_status.md")
    sub.add_parser("show-release", help="print ai_relay/tasks/release_report.md")

    args = parser.parse_args(argv)

    if args.command == "status":
        return cmd_status()
    if args.command == "show-next":
        return show_file(NEXT_PROMPT, "claude_next_prompt.md")
    if args.command == "show-review":
        return show_file(REVIEW, "chatgpt_review.md")
    if args.command == "show-packet":
        return show_file(PACKET, "review_packet.md")
    if args.command == "show-action":
        return show_file(ACTION_SUMMARY, "relay_action_summary.md")
    if args.command == "show-pipeline":
        return show_file(PIPELINE_STATUS, "relay_pipeline_status.md")
    if args.command == "show-release":
        return show_file(RELEASE_REPORT, "release_report.md")

    # argparse(required=True) prevents this; fail closed defensively.
    fail_closed(f"unknown command: {args.command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
