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

import contextlib
import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"
README = AI_RELAY / "README.md"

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
NEXT_PROMPT = pl.cnp.PROMPT


# --------------------------------------------------------------------------- #
# tiny test harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    for p in (PIPELINE_STATUS, PACKET, REVIEW, ACTION_SUMMARY, VS_SUMMARY, NEXT_PROMPT):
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
    assert_true(len(result.steps) == 5, f"all 5 steps should run, got {len(result.steps)}")
    assert_true([s.name for s in result.steps][-1] == "claude_next_prompt",
                "claude_next_prompt must be the final step")
    assert_true(result.effective_verdict == pl.rc.GREEN,
                f"benign dry-run review should be GREEN, got {result.effective_verdict}")
    assert_true("PROCEED" in (result.recommended_action or ""), "expected a PROCEED recommendation")
    assert_true(PIPELINE_STATUS.exists() and REVIEW.exists() and ACTION_SUMMARY.exists()
                and NEXT_PROMPT.exists(),
                "component + status + next-prompt outputs must exist")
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


def test_next_prompt_runs_after_consumer_and_is_mentioned() -> None:
    reset()
    with Patches(step_verifier_summary=_stub_verifier_summary_ok()):
        result = pl.run_pipeline(dry_run=True, generated_at="t")

    names = [s.name for s in result.steps]
    assert_true("relay_consumer" in names and "claude_next_prompt" in names,
                "both consumer and next-prompt steps must run")
    assert_true(names.index("claude_next_prompt") == names.index("relay_consumer") + 1,
                "next-prompt step must run immediately after the relay consumer")
    # the next-prompt component actually produced its file via delegation
    assert_true(NEXT_PROMPT.exists(), "the pipeline must write claude_next_prompt.md")
    out = NEXT_PROMPT.read_text(encoding="utf-8")
    assert_true("next smallest GREEN task" in out, "GREEN run should yield a continue-GREEN prompt")
    # the result is mentioned in both the terminal summary and the status file
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        pl.print_summary(result, dry_run=True)
    assert_true("Claude next prompt:" in buf.getvalue(), "terminal summary must mention the next prompt")
    status = PIPELINE_STATUS.read_text(encoding="utf-8")
    assert_true("claude_next_prompt" in status, "status file must mention the next-prompt step")
    assert_true("claude_next_prompt.md" in status, "status file must name the produced prompt file")
    reset()


def test_next_prompt_failure_fails_closed() -> None:
    reset()
    # Make the delegated next-prompt component report a fail-closed rc=2.
    saved_gen = pl.cnp.generate
    pl.cnp.generate = lambda **kwargs: (pl.cnp.PROMPT, 2)
    try:
        with Patches(step_verifier_summary=_stub_verifier_summary_ok()):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = pl.main([])          # default dry-run
    finally:
        pl.cnp.generate = saved_gen

    assert_true(code == 2, f"a next-prompt fail-closed must make main exit non-zero, got {code}")
    status = PIPELINE_STATUS.read_text(encoding="utf-8")
    assert_true("Overall: FAILED" in status, "status must record the failed pipeline")
    last = status  # the failing step appears as a FAIL line
    assert_true("[FAIL] claude_next_prompt" in last, "the next-prompt step must be marked FAIL")
    reset()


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
    for p in (PIPELINE_STATUS, PACKET, REVIEW, ACTION_SUMMARY, VS_SUMMARY, NEXT_PROMPT):
        assert_true(p.parent == TASKS, f"output not under ai_relay/tasks/: {p}")
    for rel in ("ai_relay/tasks/relay_pipeline_status.md",
                "ai_relay/tasks/claude_next_prompt.md"):
        code = subprocess.run(["git", "check-ignore", "-q", rel], cwd=str(ROOT)).returncode
        assert_true(code == 0, f"{rel} must be gitignored")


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


def expect_exit(fn) -> object:
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return "NO_EXIT"


def test_default_main_is_dry_run_no_key() -> None:
    reset()
    # No keys present; the default (no flags) must still run, proving dry-run.
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}

    def _boom():
        raise AssertionError("default run must not build a real OpenAI client")

    try:
        with Patches(step_verifier_summary=_stub_verifier_summary_ok()):
            # also guard the component path against accidentally going real
            saved_build = pl.orv.build_openai_client
            pl.orv.build_openai_client = _boom
            try:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = pl.main([])
            finally:
                pl.orv.build_openai_client = saved_build
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    out = buf.getvalue()
    assert_true(code == 0, f"default pipeline should succeed in dry-run, got {code}")
    assert_true("DRY-RUN" in out, "default terminal banner must say DRY-RUN")
    assert_true("REAL" not in out.replace("DRY-RUN", ""), "default run must not announce REAL")
    assert_true(REVIEW.read_text(encoding="utf-8").startswith("[dry-run]"),
                "default run must produce the canned dry-run review")
    status = PIPELINE_STATUS.read_text(encoding="utf-8")
    assert_true("DRY-RUN" in status, "status file must say DRY-RUN for the default run")
    reset()


def test_real_flag_delegates_to_openai_path_mocked() -> None:
    reset()
    saved_an = os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    captured: dict = {}

    def fake_call(prompt, *, dry_run, client):
        captured["dry_run"] = dry_run
        return "1. Classification: GREEN\n3. Local commit safe: yes"

    saved_build = pl.orv.build_openai_client
    saved_callfn = pl.orv.call_openai
    pl.orv.build_openai_client = lambda: SimpleNamespace()  # never import openai
    pl.orv.call_openai = fake_call
    try:
        # interactive stdin + exact "REAL" confirmation -> proceeds
        with Patches(step_verifier_summary=_stub_verifier_summary_ok(),
                     _stdin_is_interactive=lambda: True,
                     _prompt_confirmation=lambda: "REAL"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = pl.main(["--real"])
    finally:
        pl.orv.build_openai_client = saved_build
        pl.orv.call_openai = saved_callfn
        os.environ.pop("OPENAI_API_KEY", None)
        if saved_an is not None:
            os.environ["ANTHROPIC_API_KEY"] = saved_an

    out = buf.getvalue()
    assert_true(code == 0, f"--real pipeline should succeed with a mocked client, got {code}")
    assert_true(captured.get("dry_run") is False,
                "--real must delegate to openai_review.call_openai with dry_run=False")
    assert_true("REAL" in out, "the --real terminal banner must say REAL")
    assert_true("anthropic" not in sys.modules, "Anthropic must never be imported")
    assert_true("openai" not in sys.modules, "the OpenAI SDK must not be imported when mocked")
    status = PIPELINE_STATUS.read_text(encoding="utf-8")
    assert_true("REAL" in status, "status file must say REAL for a --real run")
    reset()


def _record_openai_call(captured: dict):
    """Patch orv so any OpenAI call is recorded (and never hits the network)."""
    def fake_call(prompt, *, dry_run, client):
        captured["called"] = True
        return "1. Classification: GREEN\n3. Local commit safe: yes"
    return fake_call


def test_real_without_confirmation_fails_closed() -> None:
    reset()
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    captured: dict = {}
    saved_build = pl.orv.build_openai_client
    saved_callfn = pl.orv.call_openai
    pl.orv.build_openai_client = lambda: SimpleNamespace()
    pl.orv.call_openai = _record_openai_call(captured)
    vs_ran = []
    try:
        # non-interactive stdin: REAL must fail closed before any step/OpenAI call
        with Patches(step_verifier_summary=lambda: vs_ran.append("vs") or pl.StepResult("verifier_summary", True, "x"),
                     _stdin_is_interactive=lambda: False):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = expect_exit(lambda: pl.main(["--real"]))
    finally:
        pl.orv.build_openai_client = saved_build
        pl.orv.call_openai = saved_callfn
        os.environ.pop("OPENAI_API_KEY", None)

    assert_true(code not in (0, "NO_EXIT"), f"--real without confirmation must fail closed, got {code}")
    assert_true(not captured.get("called"), "no OpenAI call may happen without confirmation")
    assert_true(vs_ran == [], "no pipeline step may run when confirmation is absent")
    assert_true("FAIL-CLOSED" in buf.getvalue(), "a clear fail-closed message must be printed")
    reset()


def test_real_wrong_confirmation_fails_closed() -> None:
    reset()
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    captured: dict = {}
    saved_build = pl.orv.build_openai_client
    saved_callfn = pl.orv.call_openai
    pl.orv.build_openai_client = lambda: SimpleNamespace()
    pl.orv.call_openai = _record_openai_call(captured)
    try:
        # interactive but a wrong answer -> fail closed before any OpenAI call
        with Patches(step_verifier_summary=_stub_verifier_summary_ok(),
                     _stdin_is_interactive=lambda: True,
                     _prompt_confirmation=lambda: "yes"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = expect_exit(lambda: pl.main(["--real"]))
    finally:
        pl.orv.build_openai_client = saved_build
        pl.orv.call_openai = saved_callfn
        os.environ.pop("OPENAI_API_KEY", None)

    assert_true(code not in (0, "NO_EXIT"), f"wrong confirmation must fail closed, got {code}")
    assert_true(not captured.get("called"), "no OpenAI call may happen on wrong confirmation")
    assert_true("FAIL-CLOSED" in buf.getvalue(), "a clear fail-closed message must be printed")
    reset()


def test_yes_real_override_proceeds_mocked() -> None:
    reset()
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    captured: dict = {}
    saved_build = pl.orv.build_openai_client
    saved_callfn = pl.orv.call_openai
    pl.orv.build_openai_client = lambda: SimpleNamespace()
    pl.orv.call_openai = _record_openai_call(captured)
    try:
        # --yes-real is an explicit confirmation; no prompt, non-interactive is fine
        with Patches(step_verifier_summary=_stub_verifier_summary_ok(),
                     _stdin_is_interactive=lambda: False,
                     _prompt_confirmation=lambda: (_ for _ in ()).throw(
                         AssertionError("--yes-real must not prompt"))):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = pl.main(["--yes-real"])
    finally:
        pl.orv.build_openai_client = saved_build
        pl.orv.call_openai = saved_callfn
        os.environ.pop("OPENAI_API_KEY", None)

    out = buf.getvalue()
    assert_true(code == 0, f"--yes-real should proceed, got {code}")
    assert_true(captured.get("called") is True, "--yes-real must reach the OpenAI review path")
    assert_true("REAL" in out, "--yes-real is a REAL run; banner must say REAL")
    assert_true("BILLED" in out, "--yes-real must clearly announce a billed call")
    reset()


def test_conflicting_flags_fail_closed() -> None:
    reset()
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    ran = []
    try:
        with Patches(
            step_verifier_summary=lambda: ran.append("vs") or pl.StepResult("verifier_summary", True, "x"),
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = expect_exit(lambda: pl.main(["--real", "--dry-run"]))
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    assert_true(code not in (0, "NO_EXIT"), f"conflicting flags must fail closed, got {code}")
    assert_true(ran == [], "no pipeline step may run when flags conflict")
    assert_true("FAIL-CLOSED" in buf.getvalue(), "a clear fail-closed message must be printed")


def test_render_status_states_mode() -> None:
    dry = pl.render_status(pl.PipelineResult(steps=[pl.StepResult("x", True, "ok")]),
                           dry_run=True, generated_at="t")
    real = pl.render_status(pl.PipelineResult(steps=[pl.StepResult("x", True, "ok")]),
                            dry_run=False, generated_at="t")
    assert_true("DRY-RUN" in dry and "REAL" not in dry, "dry-run status must say DRY-RUN only")
    assert_true("REAL" in real and "DRY-RUN" not in real, "real status must say REAL only")


def test_readme_documents_safe_default_and_real() -> None:
    text = README.read_text(encoding="utf-8")
    low = text.lower()
    assert_true("--real" in text, "README must document the --real flag")
    assert_true("python ai_relay/relay_pipeline.py --real" in text,
                "README must show the explicit real command")
    assert_true("default" in low and "dry-run" in low,
                "README must state the default is a dry-run")
    assert_true("free" in low, "README must state the default run is free")
    assert_true("openai api credit" in low, "README must state --real uses OpenAI API credit")
    # Pro subscription is documented as separate from OpenAI API billing
    assert_true("claude code pro" in low, "README must mention Claude Code Pro")
    assert_true("openai api billing" in low,
                "README must state Pro is separate from OpenAI API billing")
    # the REAL-mode confirmation guard is documented
    assert_true("type" in low and "real" in low,
                "README must document typing REAL to confirm a billed call")
    assert_true("--yes-real" in text, "README must document the --yes-real override")
    assert_true("billed" in low, "README must describe the real call as billed")
    assert_true("fails closed" in low or "fail closed" in low or "fail-closed" in low,
                "README must state REAL fails closed without confirmation")


def main() -> None:
    tests = [
        test_dry_run_pipeline_no_keys_no_network,
        test_step_failure_stops_later_steps,
        test_missing_packet_fails_closed_through_components,
        test_real_mode_delegates_to_openai_module_mocked,
        test_next_prompt_runs_after_consumer_and_is_mentioned,
        test_next_prompt_failure_fails_closed,
        test_default_main_is_dry_run_no_key,
        test_real_flag_delegates_to_openai_path_mocked,
        test_real_without_confirmation_fails_closed,
        test_real_wrong_confirmation_fails_closed,
        test_yes_real_override_proceeds_mocked,
        test_conflicting_flags_fail_closed,
        test_render_status_states_mode,
        test_readme_documents_safe_default_and_real,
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
