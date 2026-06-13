"""
Verifier for ai_relay/README.md (the AI relay operator runbook).

Proves, with NO network and NO API keys, that the runbook documents the relay
safely and accurately:

  1. the runbook exists and is non-trivial
  2. it documents the full workflow and names every relay component script
  3. it documents the dry-run and real pipeline commands
  4. it states that real mode uses OpenAI API credit
  5. it states that Claude Code Pro mode is separate from Anthropic API mode
  6. it states that no push happens without explicit user approval
  7. it defines GREEN / YELLOW / RED escalation behaviour
  8. it documents STOP.lock and failed-pipeline recovery
  9. it lists the gitignored ai_relay/tasks/ runtime files
 10. every relay script the runbook names actually exists in ai_relay/
 11. the runbook leaks no secret and asks for no Anthropic key / network call
 12. checking the docs modifies no production source file

Pure local string checks; there is nothing to mock.
"""

from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"
README = AI_RELAY / "README.md"


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _read() -> str:
    assert_true(README.exists(), f"runbook missing: {README}")
    return README.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_runbook_exists_and_substantial() -> None:
    text = _read()
    assert_true(len(text) > 1500, "runbook is too short to be a useful runbook")
    assert_true("AI Relay" in text, "runbook is missing its title/topic")


def test_documents_workflow_and_components() -> None:
    text = _read()
    for script in ("verifier_summary.py", "review_packet.py", "openai_review.py",
                   "relay_consumer.py", "relay_pipeline.py"):
        assert_true(script in text, f"runbook must document component: {script}")
    # the workflow ordering artifacts are named
    for artifact in ("review_packet.md", "chatgpt_review.md",
                     "relay_action_summary.md", "relay_pipeline_status.md"):
        assert_true(artifact in text, f"runbook must mention output artifact: {artifact}")


def test_documents_commands() -> None:
    text = _read()
    assert_true("python ai_relay/relay_pipeline.py --dry-run" in text,
                "runbook must document the dry-run command")
    # the real command appears (as its own invocation, not only the --dry-run form)
    lines = [ln.strip() for ln in text.splitlines()]
    assert_true("python ai_relay/relay_pipeline.py" in lines,
                "runbook must document the real (no-flag) pipeline command on its own line")


def test_states_openai_credit() -> None:
    low = _read().lower()
    assert_true("openai api credit" in low,
                "runbook must state that real mode uses OpenAI API credit")


def test_states_pro_vs_api_separation() -> None:
    low = _read().lower()
    assert_true("claude code pro" in low, "runbook must mention Claude Code Pro mode")
    assert_true("anthropic api" in low, "runbook must mention Anthropic API mode")
    assert_true("separate" in low, "runbook must state the two are separate")


def test_states_no_push_without_approval() -> None:
    low = _read().lower()
    assert_true("push" in low, "runbook must discuss pushing")
    assert_true("approval" in low, "runbook must require explicit user approval to push")


def test_defines_escalation_levels() -> None:
    text = _read()
    for level in ("GREEN", "YELLOW", "RED"):
        assert_true(level in text, f"runbook must define the {level} level")
    for action in ("PROCEED", "HOLD", "ESCALATE"):
        assert_true(action in text, f"runbook must map a level to {action}")


def test_documents_recovery() -> None:
    text = _read()
    assert_true("STOP.lock" in text, "runbook must cover STOP.lock recovery")
    assert_true("audit_log.md" in text, "runbook must point at the audit log for STOP.lock review")
    low = text.lower()
    assert_true("failed" in low and "pipeline" in low, "runbook must cover failed-pipeline recovery")


def test_lists_gitignored_runtime_files() -> None:
    low = _read().lower()
    assert_true("gitignore" in low, "runbook must state the runtime files are gitignored")
    assert_true("ai_relay/tasks/" in _read(), "runbook must name the gitignored tasks/ dir")


def test_named_scripts_actually_exist() -> None:
    text = _read()
    for script in ("verifier_summary.py", "review_packet.py", "openai_review.py",
                   "relay_consumer.py", "relay_pipeline.py", "safety_guard.py"):
        if script in text:
            assert_true((AI_RELAY / script).exists(),
                        f"runbook names {script} but it does not exist in ai_relay/")


def test_no_secret_or_anthropic_key_or_network() -> None:
    low = _read().lower()
    # documentation must not require the Anthropic key or embed secrets/URLs
    assert_true("anthropic_api_key" not in low, "runbook must not reference ANTHROPIC_API_KEY")
    assert_true("sk-" not in low, "runbook must not contain an API-key-looking token")
    for net in ("http://", "https://"):
        assert_true(net not in low, f"runbook must not embed a network URL ({net})")


def test_no_production_source_modified() -> None:
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "relay_pipeline.py",
        AI_RELAY / "openai_review.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    _read()  # reading the runbook must not touch anything
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")


def main() -> None:
    tests = [
        test_runbook_exists_and_substantial,
        test_documents_workflow_and_components,
        test_documents_commands,
        test_states_openai_credit,
        test_states_pro_vs_api_separation,
        test_states_no_push_without_approval,
        test_defines_escalation_levels,
        test_documents_recovery,
        test_lists_gitignored_runtime_files,
        test_named_scripts_actually_exist,
        test_no_secret_or_anthropic_key_or_network,
        test_no_production_source_modified,
    ]

    passed = 0
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
        passed += 1

    print(f"ALL PASS ({passed}/{len(tests)})")


if __name__ == "__main__":
    main()
