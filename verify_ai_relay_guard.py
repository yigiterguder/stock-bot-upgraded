from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"
TASKS = AI_RELAY / "tasks"
STOP_LOCK = AI_RELAY / "STOP.lock"

CLAUDE_OUTPUT = TASKS / "claude_output.md"
CHATGPT_REVIEW = TASKS / "chatgpt_review.md"
GIT_DIFF = TASKS / "git_diff.txt"

ORCHESTRATOR = AI_RELAY / "orchestrator.py"


def run_orchestrator() -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["AI_RELAY_TEST_MODE"] = "1"

    return subprocess.run(
        [sys.executable, str(ORCHESTRATOR)],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        env=env,
    )


def reset_files() -> None:
    STOP_LOCK.unlink(missing_ok=True)
    TASKS.mkdir(parents=True, exist_ok=True)
    CLAUDE_OUTPUT.write_text("", encoding="utf-8")
    CHATGPT_REVIEW.write_text("", encoding="utf-8")
    GIT_DIFF.write_text("", encoding="utf-8")


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def test_safe_text_passes() -> None:
    reset_files()
    CLAUDE_OUTPUT.write_text(
        "This task only adds a verifier and does not change trading behavior.",
        encoding="utf-8",
    )

    result = run_orchestrator()

    assert_true(result.returncode == 0, result.stdout + result.stderr)
    assert_true("AI relay guard: PASS" in result.stdout, result.stdout)
    assert_true(not STOP_LOCK.exists(), "STOP.lock should not exist for safe text")


def test_go_live_creates_stop_lock() -> None:
    reset_files()
    CLAUDE_OUTPUT.write_text("GO_LIVE=True", encoding="utf-8")

    result = run_orchestrator()

    assert_true(result.returncode != 0, "Risky text should fail")
    assert_true("SAFETY STOP" in result.stdout, result.stdout + result.stderr)
    assert_true(STOP_LOCK.exists(), "STOP.lock should be created")


def test_stop_lock_blocks_orchestrator() -> None:
    reset_files()
    STOP_LOCK.write_text("manual stop", encoding="utf-8")

    result = run_orchestrator()

    assert_true(result.returncode != 0, "Existing STOP.lock should block")
    assert_true("STOP.lock exists" in result.stdout, result.stdout + result.stderr)


def test_git_diff_strategy_config_blocks() -> None:
    reset_files()
    GIT_DIFF.write_text(
        "diff --git a/strategy_config.json b/strategy_config.json\n"
        "+  \"go_live\": true\n",
        encoding="utf-8",
    )

    result = run_orchestrator()

    assert_true(result.returncode != 0, "strategy_config diff should block")
    assert_true("SAFETY STOP" in result.stdout, result.stdout + result.stderr)
    assert_true(STOP_LOCK.exists(), "STOP.lock should be created")


def test_popup_mocked_in_test_mode() -> None:
    reset_files()
    CLAUDE_OUTPUT.write_text("GO_LIVE=True", encoding="utf-8")

    result = run_orchestrator()

    assert_true(result.returncode != 0, "Risky text should fail")
    assert_true("[POPUP MOCK]" in result.stdout, result.stdout + result.stderr)


def main() -> None:
    tests = [
        test_safe_text_passes,
        test_go_live_creates_stop_lock,
        test_stop_lock_blocks_orchestrator,
        test_git_diff_strategy_config_blocks,
        test_popup_mocked_in_test_mode,
    ]

    passed = 0

    for test in tests:
        reset_files()
        try:
            test()
        finally:
            reset_files()

        print(f"PASS {test.__name__}")
        passed += 1

    print(f"ALL PASS ({passed}/{len(tests)})")


if __name__ == "__main__":
    main()