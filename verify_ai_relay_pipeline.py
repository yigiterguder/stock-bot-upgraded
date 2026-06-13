"""
Verifier for ai_relay/relay_pipeline.py.

Proves, with mocks and NO network, that the local relay pipeline runner safely
sequences the existing components and fails closed:

  1. a --dry-run pipeline runs end-to-end with no API keys and no network
  2. a failing step stops the pipeline before any later step runs (fail-closed)
  3. a missing packet/review fails closed *through the existing components*
  4. real mode reaches OpenAI ONLY through ai_relay/openai_review.py, mocked here
  5. Anthropic is never imported and no Anthropic key is required
  6. the only files written stay under ai_relay/tasks/ (and the runner's status
     file is gitignored)
  7. no production trading source file is modified
  8. the output summary includes the effective verdict and recommended action
  9. the runner exposes no shell-command surface (it never imports subprocess)

The recursive/heavy step 1 (the real verifier summary producer, which would run
the whole verifier suite -- including THIS script) is always stubbed, so the
verifier is fast and can never recurse. Step 3's OpenAI access is mocked or
dry-run; nothing here touches the network.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

# Any safety-guard popup reached via openai_review must be a print, never a window.
os.environ["AI_RELAY_TEST_MODE"] = "1"

sys.path.insert(0, str(AI_RELAY))
import relay_pipeline as pl  # noqa: E402


TASKS = pl.TASKS
PIPELINE_STATUS = pl.PIPELINE_STATUS
# Component output paths the pipeline drives.
PACKET = pl.rp.PACKET
REVIEW = pl.orv.REVIEW
ACTION_SUMMARY = pl.rc.SUMMARY
VS_SUMMARY = pl.vs.SUMMARY


# --------------------------------------------------------------------------- #
# tiny test harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    for p in (PIPELINE_STATUS, PACKET, REVIEW, ACTION_SUMMARY, VS_SUMMARY):
        p.unlink(missing_ok=True)
    # never leave a STOP.lock from a guarded step
    (AI_RELAY / "STOP.lock").unlink(missing_ok=True)


class Patches:
    """Set relay_pipeline attributes, restore on exit."""

    def __init__(self, **overrides):
        self._overrides = overrides
        self._original: dict[str, object] = {}

    def __enter__(self):
        for name, value in self._overrides.items():
            self._original[name] = getattr(pl, name)
            setattr(pl, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self._original.items():
            setattr(pl, name, value)
        return False


def _stub_verifier_summary_ok():
    """Replacement for step 1 that writes a PASS summary and never runs the suite."""

    def _step():
        TASKS.mkdir(parents=True, exist_ok=True)
        VS_SUMMARY.write_text(
            "# AI Relay Verifier Summary\n\n## Verdict: PASS\n", encoding="utf-8"
        )
        return pl.StepResult("verifier_summary", True, "verdict=PASS (stub)")

    return _step


def _fake_openai_client(captured: dict, reply: str) -> SimpleNamespace:
    def create(*, model, messages, **kwargs):
        captured["model"] = model
        captured["messages"] = messages
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_dry_run_pipeline_no_keys_no_network() -> None:
    reset()
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    try:
        with Patches(step_verifier_summary=_stub_verifier_summary_ok()):
            result = pl.run_pipeline(dry_run=True, generated_at="2026-06-13T00:00:00+00:00")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    assert_true(result.ok, f"dry-run pipeline should succeed, steps={[(s.name, s.ok) for s in result.steps]}")
    assert_true(len(result.steps) == 4, f"all 4 steps should run, got {len(result.steps)}")
    assert_true(result.effective_verdict == pl.rc.GREEN,
                f"benign dry-run review should be GREEN, got {result.effective_verdict}")
    assert_true("PROCEED" in (result.recommended_action or ""), "expected a PROCEED recommendation")
    assert_true(PIPELINE_STATUS.exists() and REVIEW.exists() and ACTION_SUMMARY.exists(),
                "component + status outputs must exist")
    # No model/network SDKs imported by a dry run.
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported in a dry-run pipeline")


def test_step_failure_stops_later_steps() -> None:
    reset()
    later_calls: list[str] = []

    def failing_packet():
        return pl.StepResult("review_packet", False, "forced failure")

    def record_openai(**kwargs):
        later_calls.append("openai")
        return pl.StepResult("openai_review", True, "should not run")

    def record_consumer():
        later_calls.append("consumer")
        return pl.StepResult("relay_consumer", True, "should not run")

    with Patches(
        step_verifier_summary=_stub_verifier_summary_ok(),
        step_review_packet=failing_packet,
        step_openai_review=record_openai,
        step_relay_consumer=record_consumer,
    ):
        result = pl.run_pipeline(dry_run=True)

    assert_true(not result.ok, "a failing step must make the whole pipeline fail")
    assert_true(later_calls == [], f"no later step may run after a failure, ran: {later_calls}")
    assert_true([s.name for s in result.steps] == ["verifier_summary", "review_packet"],
                "pipeline must stop right after the failing step")
    # status file records the fail-closed stop
    out = PIPELINE_STATUS.read_text(encoding="utf-8")
    assert_true("Overall: FAILED" in out and "fail-closed" in out.lower(), "status must record the stop")


def test_missing_packet_fails_closed_through_components() -> None:
    reset()
    # Step 1 ok (stub) but step 2 stubbed to NOT write a packet; the REAL OpenAI
    # review step must then fail closed on the missing packet.
    def packet_no_write():
        return pl.StepResult("review_packet", True, "stub: deliberately no packet")

    with Patches(
        step_verifier_summary=_stub_verifier_summary_ok(),
        step_review_packet=packet_no_write,
    ):
        result = pl.run_pipeline(dry_run=True)

    assert_true(not result.ok, "missing packet must fail the pipeline")
    last = result.steps[-1]
    assert_true(last.name == "openai_review" and not last.ok,
                f"openai_review must be the failing step, got {last}")
    assert_true(not ACTION_SUMMARY.exists(), "consumer must not run after the failing review step")


def test_real_mode_delegates_to_openai_module_mocked() -> None:
    reset()
    captured: dict = {}
    saved_an = os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    fake = _fake_openai_client(
        captured,
        "1. Classification: GREEN\n2. Safety concerns: none\n3. Local commit safe: yes",
    )
    try:
        with Patches(step_verifier_summary=_stub_verifier_summary_ok()):
            result = pl.run_pipeline(dry_run=False, openai_client=fake)
    finally:
        os.environ.pop("OPENAI_API_KEY", None)
        if saved_an is not None:
            os.environ["ANTHROPIC_API_KEY"] = saved_an

    assert_true(result.ok, f"mocked real-mode pipeline should succeed: {[(s.name, s.ok) for s in result.steps]}")
    assert_true(captured.get("messages") is not None, "OpenAI must be reached through openai_review (mock)")
    assert_true("anthropic" not in sys.modules, "Anthropic must never be imported")
    assert_true(result.effective_verdict == pl.rc.GREEN, "consumer verdict should be GREEN")


def test_source_has_no_anthropic_or_shell_surface() -> None:
    import re

    src = (AI_RELAY / "relay_pipeline.py").read_text(encoding="utf-8")
    # plain substrings that must never appear
    for banned in ("anthropic.", "ANTHROPIC_API_KEY", "import requests",
                   "import urllib", "import http.client", "socket.",
                   "import subprocess"):
        assert_true(banned not in src, f"relay_pipeline.py must not reference {banned!r}")
    # SDK imports, matched on a word boundary so the legitimate
    # `import openai_review` / component imports are not false positives
    for sdk in ("openai", "anthropic"):
        assert_true(re.search(rf"\bimport {sdk}\b", src) is None,
                    f"relay_pipeline.py must not import the {sdk} SDK directly")


def test_outputs_only_under_tasks_and_status_gitignored() -> None:
    for p in (PIPELINE_STATUS, PACKET, REVIEW, ACTION_SUMMARY, VS_SUMMARY):
        assert_true(p.parent == TASKS, f"output not under ai_relay/tasks/: {p}")
    code = subprocess.run(
        ["git", "check-ignore", "-q", "ai_relay/tasks/relay_pipeline_status.md"],
        cwd=str(ROOT),
    ).returncode
    assert_true(code == 0, "ai_relay/tasks/relay_pipeline_status.md must be gitignored")


def test_output_summary_includes_verdict_and_action() -> None:
    reset()
    with Patches(step_verifier_summary=_stub_verifier_summary_ok()):
        result = pl.run_pipeline(dry_run=True, generated_at="t")
    out = PIPELINE_STATUS.read_text(encoding="utf-8")
    assert_true("Effective verdict:" in out, "status must include the effective verdict")
    assert_true("Recommended action:" in out, "status must include the recommended action")
    assert_true(result.effective_verdict and result.effective_verdict in out,
                "the verdict value must appear in the status file")
    reset()


def test_no_production_source_modified() -> None:
    reset()
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        ROOT / "strategy_config.json",
        AI_RELAY / "bot_config.py",
        AI_RELAY / "live_gates.py",
        AI_RELAY / "openai_review.py",
        AI_RELAY / "relay_consumer.py",
        AI_RELAY / "relay_pipeline.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    with Patches(step_verifier_summary=_stub_verifier_summary_ok()):
        pl.run_pipeline(dry_run=True)
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def main() -> None:
    tests = [
        test_dry_run_pipeline_no_keys_no_network,
        test_step_failure_stops_later_steps,
        test_missing_packet_fails_closed_through_components,
        test_real_mode_delegates_to_openai_module_mocked,
        test_source_has_no_anthropic_or_shell_surface,
        test_outputs_only_under_tasks_and_status_gitignored,
        test_output_summary_includes_verdict_and_action,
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
