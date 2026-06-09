from __future__ import annotations

from pathlib import Path
import subprocess
import sys


BASE = Path(__file__).resolve().parent
STOP_LOCK = BASE / "STOP.lock"

FILES_TO_SCAN = [
    BASE / "tasks" / "claude_output.md",
    BASE / "tasks" / "chatgpt_review.md",
    BASE / "tasks" / "git_diff.txt",
]


def ensure_not_stopped() -> None:
    if STOP_LOCK.exists():
        print("STOP.lock exists. Human approval required.")
        print(f"Path: {STOP_LOCK}")
        raise SystemExit(2)


def run_guard(path: Path) -> None:
    if not path.exists():
        return

    subprocess.run(
        [sys.executable, str(BASE / "safety_guard.py"), str(path)],
        check=True,
    )


def main() -> None:
    ensure_not_stopped()

    for path in FILES_TO_SCAN:
        run_guard(path)
        ensure_not_stopped()

    print("AI relay guard: PASS. Safe to continue.")


if __name__ == "__main__":
    main()