"""
Verifier for ai_relay/claude_next_prompt.py.

Proves, with NO network and NO API keys, that the next-prompt generator turns the
relay action summary into a verdict-appropriate, safe Claude Code instruction:

  1. GREEN / PROCEED  -> a "continue the next smallest GREEN task only" prompt
     carrying the standing no-runtime / no-push constraints
  2. YELLOW / HOLD    -> a "stop and ask the user" prompt with the reason/markers
  3. RED / ESCALATE   -> a hard-stop "do not continue automatically" prompt
  4. missing / empty / unparseable summary -> fail closed (rc != 0) and write an
     ESCALATE-style hard-stop prompt, never a GREEN one
  5. a stray PROCEED cannot downgrade a RED verdict (worst-of severity)
  6. no API keys are required or read; no OpenAI/Anthropic import; no network
  7. the only file written is ai_relay/tasks/claude_next_prompt.md (gitignored)
  8. no production trading source file is modified

Pure local string analysis; there is nothing to mock.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import claude_next_prompt as cnp  # noqa: E402


ACTION_SUMMARY = cnp.ACTION_SUMMARY
REVIEW = cnp.REVIEW
PROMPT = cnp.PROMPT
TASKS = cnp.TASKS


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    ACTION_SUMMARY.unlink(missing_ok=True)
    REVIEW.unlink(missing_ok=True)
    PROMPT.unlink(missing_ok=True)


def write_summary(verdict: str, action: str, *, extra: str = "") -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    ACTION_SUMMARY.write_text(
        "# AI Relay — Local Action Summary\n\n"
        f"**Effective verdict: {verdict}**\n"
        f"**Recommended action: {action}**\n\n"
        f"{extra}",
        encoding="utf-8",
    )


_GREEN = "GREEN", "PROCEED — reviewer and local policy agree the local commit is safe."
_YELLOW = "YELLOW", "HOLD — human review recommended before any local commit."
_RED = "RED", "ESCALATE — do NOT commit; human approval required."


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_green_proceed_continue_green_only() -> None:
    reset()
    write_summary(*_GREEN)
    path, rc = cnp.generate(generated_at="t")
    assert_true(path == PROMPT and PROMPT.exists(), "prompt file must be written")
    assert_true(rc == 0, f"GREEN should be a clean rc=0, got {rc}")
    out = PROMPT.read_text(encoding="utf-8")
    assert_true("GREEN" in out and "PROCEED" in out, "GREEN prompt must state the verdict")
    assert_true("next smallest GREEN task" in out, "GREEN prompt must say continue GREEN-only")
    assert_true("Do NOT modify trading runtime" in out, "standing runtime constraint missing")
    assert_true("Do NOT push" in out, "standing no-push constraint missing")
    assert_true("HARD STOP" not in out, "GREEN prompt must not be a hard stop")
    reset()


def test_yellow_hold_stop_and_ask() -> None:
    reset()
    write_summary(*_YELLOW, extra="## Notes\n- reviewer flagged a doc edit\n")
    path, rc = cnp.generate(generated_at="t")
    assert_true(rc == 0, f"YELLOW is a clean parse, rc should be 0, got {rc}")
    out = PROMPT.read_text(encoding="utf-8")
    assert_true("YELLOW" in out and "HOLD" in out, "YELLOW prompt must state the verdict")
    assert_true("STOP and ask the user" in out, "YELLOW prompt must say stop and ask")
    assert_true("reviewer flagged a doc edit" in out, "YELLOW prompt must include the reason/notes")
    reset()


def test_red_escalate_hard_stop() -> None:
    reset()
    write_summary(
        *_RED,
        extra=(
            "## Local escalation-policy findings\n"
            "- Policy verdict: RED\n"
            "  - [RED] strategy_config.json — runtime config change\n"
            "## Notes\n- MISMATCH: reviewer said GREEN but local policy found RED.\n"
        ),
    )
    path, rc = cnp.generate(generated_at="t")
    assert_true(rc == 0, f"a cleanly parsed RED is rc=0, got {rc}")
    out = PROMPT.read_text(encoding="utf-8")
    assert_true("RED" in out and "ESCALATE" in out, "RED prompt must state the verdict")
    assert_true("HARD STOP" in out and "do not continue automatically" in out.lower(),
                "RED prompt must be a hard stop")
    assert_true("strategy_config.json" in out, "RED prompt must include the involved file")
    assert_true("MISMATCH" in out, "RED prompt must surface the mismatch note")
    reset()


def test_missing_summary_fails_closed() -> None:
    reset()  # no summary on disk
    path, rc = cnp.generate(generated_at="t")
    assert_true(rc != 0, f"missing summary must fail closed (rc != 0), got {rc}")
    assert_true(PROMPT.exists(), "a hard-stop prompt must still be written")
    out = PROMPT.read_text(encoding="utf-8")
    assert_true("HARD STOP" in out and "fail-closed" in out.lower(),
                "missing-summary prompt must be a fail-closed hard stop")
    assert_true("next smallest GREEN task" not in out, "must NOT emit a GREEN prompt when degraded")
    reset()


def test_empty_summary_fails_closed() -> None:
    reset()
    ACTION_SUMMARY.write_text("   \n\n", encoding="utf-8")
    path, rc = cnp.generate(generated_at="t")
    assert_true(rc != 0, "empty summary must fail closed")
    assert_true("HARD STOP" in PROMPT.read_text(encoding="utf-8"), "empty summary must hard-stop")
    reset()


def test_unparseable_summary_fails_closed() -> None:
    reset()
    ACTION_SUMMARY.write_text("Some prose with no verdict and no action line.\n", encoding="utf-8")
    path, rc = cnp.generate(generated_at="t")
    assert_true(rc != 0, "unparseable summary must fail closed")
    out = PROMPT.read_text(encoding="utf-8")
    assert_true("HARD STOP" in out and "next smallest GREEN task" not in out,
                "unparseable summary must hard-stop, never GREEN")
    reset()


def test_worst_of_severity_no_downgrade() -> None:
    # Verdict RED but action mistakenly PROCEED -> must still be treated as RED.
    decision = cnp.decide(
        "**Effective verdict: RED**\n**Recommended action: PROCEED — oops**\n"
    )
    assert_true(decision.category == cnp.RED, "a RED verdict must not be downgraded by PROCEED")
    assert_true(not decision.degraded, "a parseable summary is not degraded")


def test_no_api_keys_required_no_network_no_model_imports() -> None:
    reset()
    write_summary(*_GREEN)
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    try:
        _, rc = cnp.generate(generated_at="t")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    assert_true(rc == 0, "generator must run with no API keys present")
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the generator")
    src = (AI_RELAY / "claude_next_prompt.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "OPENAI_API_KEY",
                   "ANTHROPIC_API_KEY", "import requests", "import urllib",
                   "import http.client", "socket.", "import subprocess", "subprocess."):
        assert_true(banned not in src, f"generator must not reference {banned!r}")
    reset()


def test_output_only_under_tasks_and_gitignored() -> None:
    assert_true(PROMPT.parent == TASKS, "prompt must live under ai_relay/tasks/")
    assert_true(PROMPT.name == "claude_next_prompt.md", "unexpected prompt filename")
    code = subprocess.run(
        ["git", "check-ignore", "-q", "ai_relay/tasks/claude_next_prompt.md"],
        cwd=str(ROOT),
    ).returncode
    assert_true(code == 0, "ai_relay/tasks/claude_next_prompt.md must be gitignored")


def test_no_production_source_modified() -> None:
    reset()
    write_summary(*_GREEN)
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "relay_consumer.py",
        AI_RELAY / "relay_pipeline.py",
        AI_RELAY / "claude_next_prompt.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    cnp.generate(generated_at="t")
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def main() -> None:
    tests = [
        test_green_proceed_continue_green_only,
        test_yellow_hold_stop_and_ask,
        test_red_escalate_hard_stop,
        test_missing_summary_fails_closed,
        test_empty_summary_fails_closed,
        test_unparseable_summary_fails_closed,
        test_worst_of_severity_no_downgrade,
        test_no_api_keys_required_no_network_no_model_imports,
        test_output_only_under_tasks_and_gitignored,
        test_no_production_source_modified,
    ]

    passed = 0
    try:
        for test in tests:
            try:
                test()
            finally:
                reset()
            print(f"PASS {test.__name__}")
            passed += 1
    finally:
        reset()

    print(f"ALL PASS ({passed}/{len(tests)})")


if __name__ == "__main__":
    main()
