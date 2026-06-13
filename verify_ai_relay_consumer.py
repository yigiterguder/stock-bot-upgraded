"""
Verifier for ai_relay/relay_consumer.py.

Proves, with NO network and NO API keys, that the relay consumer is a safe,
read-only, local labeller:

  1. a missing review fails closed (no summary is written)
  2. an empty review fails closed
  3. a GREEN, commit-safe review yields PROCEED and a written summary
  4. a RED review (risky path + marker) yields ESCALATE
  5. a reviewer/policy MISMATCH (stated GREEN but a risky marker present) is
     surfaced and raises the effective verdict
  6. an unparseable reviewer verdict fails closed to YELLOW (never GREEN)
  7. the local escalation_policy is what drives the policy verdict (integration)
  8. the ONLY file written is ai_relay/tasks/relay_action_summary.md; the input
     review is left untouched, and that output path is gitignored
  9. neither OpenAI nor Anthropic is imported, and no network lib is referenced
 10. running the verifier modifies no production source file

Everything here is pure local string analysis; there is nothing to mock.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import relay_consumer as rc  # noqa: E402


REVIEW = rc.REVIEW
SUMMARY = rc.SUMMARY
TASKS = rc.TASKS


# --------------------------------------------------------------------------- #
# tiny test harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    REVIEW.unlink(missing_ok=True)
    SUMMARY.unlink(missing_ok=True)


def write_review(text: str) -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    REVIEW.write_text(text, encoding="utf-8")


def expect_exit(fn) -> object:
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return "NO_EXIT"


_GREEN_REVIEW = (
    "1. Classification: GREEN\n"
    "2. Safety concerns: none; changes are limited to local ai_relay tooling.\n"
    "3. Local commit safe: yes\n"
    "4. Required escalation: none\n"
    "5. Next action: proceed with the local commit.\n"
)


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_missing_review_fails_closed() -> None:
    reset()
    code = expect_exit(rc.produce)
    assert_true(code not in (0, "NO_EXIT"), f"missing review must fail closed, got {code}")
    assert_true(not SUMMARY.exists(), "no summary may be written without a review")


def test_empty_review_fails_closed() -> None:
    reset()
    write_review("   \n\n")
    code = expect_exit(rc.produce)
    assert_true(code not in (0, "NO_EXIT"), f"empty review must fail closed, got {code}")
    assert_true(not SUMMARY.exists(), "no summary may be written for an empty review")


def test_green_review_proceeds() -> None:
    reset()
    write_review(_GREEN_REVIEW)
    path = rc.produce(generated_at="2026-06-13T00:00:00+00:00")
    assert_true(path == SUMMARY and SUMMARY.exists(), "summary not written for GREEN review")
    out = SUMMARY.read_text(encoding="utf-8")
    assert_true("Effective verdict: GREEN" in out, "GREEN review should be effective GREEN")
    assert_true("PROCEED" in out, "GREEN + commit-safe should recommend PROCEED")
    reset()


def test_red_review_escalates() -> None:
    reset()
    write_review(
        "1. Classification: RED\n"
        "2. Safety concerns: this wants to edit strategy_config.json.\n"
        "3. Local commit safe: no\n"
        "4. Required escalation: human must approve.\n"
        "5. Next action: set GO_LIVE=True after review.\n"
    )
    rc.produce(generated_at="t")
    out = SUMMARY.read_text(encoding="utf-8")
    assert_true("Effective verdict: RED" in out, "RED review should be effective RED")
    assert_true("ESCALATE" in out, "RED review must recommend ESCALATE")
    reset()


def test_mismatch_is_surfaced() -> None:
    reset()
    # Reviewer claims GREEN but the body carries a risky marker.
    write_review(
        "1. Classification: GREEN\n"
        "2. Safety concerns: none.\n"
        "3. Local commit safe: yes\n"
        "5. Next action: call submit_order to test the path.\n"
    )
    analysis = rc.analyze(REVIEW.read_text(encoding="utf-8"))
    assert_true(analysis.stated_verdict == "GREEN", "stated verdict should parse as GREEN")
    assert_true(analysis.effective == rc.RED, f"marker must raise effective to RED, got {analysis.effective}")
    assert_true(any("MISMATCH" in n for n in analysis.notes), "a GREEN/RED mismatch must be noted")
    reset()


def test_unparseable_verdict_fails_closed_to_yellow() -> None:
    reset()
    write_review("The diff looks fine to me overall. No structured verdict here.\n")
    analysis = rc.analyze(REVIEW.read_text(encoding="utf-8"))
    assert_true(analysis.stated_verdict is None, "no verdict should be parsed")
    assert_true(analysis.effective in (rc.YELLOW, rc.RED), "unparseable verdict must not be GREEN")
    assert_true(any("fail-closed" in n.lower() for n in analysis.notes), "fail-closed note expected")
    reset()


def test_policy_integration_drives_verdict() -> None:
    # Prove the escalation_policy module is what classifies referenced paths.
    analysis = rc.analyze(
        "Classification: GREEN\nLocal commit safe: yes\n"
        "We changed bot_config.py in this round.\n"
    )
    # bot_config.py is RED per escalation_policy; it must dominate.
    assert_true(analysis.classification.level == rc.RED, "escalation_policy should rate bot_config.py RED")
    assert_true(analysis.effective == rc.RED, "policy RED must drive the effective verdict")
    found = [f.subject for f in analysis.classification.findings]
    assert_true("bot_config.py" in found, "the referenced path must appear in policy findings")


def test_writes_only_summary_and_input_untouched() -> None:
    reset()
    write_review(_GREEN_REVIEW)
    before = REVIEW.stat().st_mtime_ns
    rc.produce(generated_at="t")
    assert_true(SUMMARY.parent == TASKS, "summary must live under ai_relay/tasks/")
    assert_true(SUMMARY.name == "relay_action_summary.md", "unexpected summary filename")
    assert_true(REVIEW.stat().st_mtime_ns == before, "the input review must not be modified")
    assert_true(REVIEW.read_text(encoding="utf-8") == _GREEN_REVIEW, "review content changed")
    reset()


def test_output_path_is_gitignored() -> None:
    code = subprocess.run(
        ["git", "check-ignore", "-q", "ai_relay/tasks/relay_action_summary.md"],
        cwd=str(ROOT),
    ).returncode
    assert_true(code == 0, "ai_relay/tasks/relay_action_summary.md must be gitignored")


def test_source_has_no_model_or_network_refs() -> None:
    src = (AI_RELAY / "relay_consumer.py").read_text(encoding="utf-8")
    for banned in ("import openai", "openai.", "import anthropic", "anthropic.",
                   "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                   "import requests", "import urllib", "import http.client", "socket."):
        assert_true(banned not in src, f"relay_consumer.py must not reference {banned!r}")
    # and it never imported a network SDK at runtime
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the consumer")


def test_no_production_source_modified() -> None:
    reset()
    write_review(_GREEN_REVIEW)
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "escalation_policy.py",
        AI_RELAY / "openai_review.py",
        AI_RELAY / "relay_consumer.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    rc.produce(generated_at="t")
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def main() -> None:
    tests = [
        test_missing_review_fails_closed,
        test_empty_review_fails_closed,
        test_green_review_proceeds,
        test_red_review_escalates,
        test_mismatch_is_surfaced,
        test_unparseable_verdict_fails_closed_to_yellow,
        test_policy_integration_drives_verdict,
        test_writes_only_summary_and_input_untouched,
        test_output_path_is_gitignored,
        test_source_has_no_model_or_network_refs,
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
