"""
Verifier for ai_relay/verifier_summary.py.

Proves, with mocks and NO network, that the verifier-summary producer is a safe,
read-only-by-effect, GREEN tool:

  1. it runs without network and without any API keys in the environment
  2. only the allowlisted local commands ever run (git status --short,
     python verify_*.py, python run_analysis.py); anything else fails closed
  3. failures are summarised fail-closed: a failing verifier is named with its
     return code and forces a FAIL verdict; a non-zero run_analysis exit also
     forces FAIL — failures are never hidden
  4. an all-green run yields a PASS verdict with accurate pass/fail counts
  5. the only file written is ai_relay/tasks/verifier_summary.md, and that path
     is gitignored (runtime files stay out of version control)
  6. running the producer modifies no production source file
  7. the source imports no network / API client libraries
  8. review_packet.py can fold the produced summary into review_packet.md

Subprocess is mocked for the controlled-content tests via verifier_summary
._raw_run; no real verifier, run_analysis, or network call is ever made here.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import verifier_summary as vs  # noqa: E402
import review_packet as rp  # noqa: E402


SUMMARY = vs.SUMMARY
TASKS = vs.TASKS


# --------------------------------------------------------------------------- #
# tiny test harness (mirrors verify_ai_relay_packet.py style)
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    SUMMARY.unlink(missing_ok=True)
    rp.PACKET.unlink(missing_ok=True)


def expect_exit(fn) -> object:
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return "NO_EXIT"


class Patches:
    """Set verifier_summary attributes, restore on exit."""

    def __init__(self, **overrides):
        self._overrides = overrides
        self._original: dict[str, object] = {}

    def __enter__(self):
        for name, value in self._overrides.items():
            self._original[name] = getattr(vs, name)
            setattr(vs, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self._original.items():
            setattr(vs, name, value)
        return False


def _run_mock(rc_by_script: dict[str, int], status_out: str = ""):
    """Replacement for _raw_run answering from a {script-name: rc} map.

    Records every command it sees so callers can assert only allowlisted
    commands were dispatched. git status --short returns ``status_out``.
    """
    seen: list[list[str]] = []

    def fake(cmd, **kwargs):
        seen.append(list(cmd))
        if cmd[:3] == ["git", "status", "--short"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=status_out, stderr="")
        script = cmd[-1]
        code = rc_by_script.get(script, 0)
        return subprocess.CompletedProcess(cmd, code, stdout="", stderr="")

    fake.seen = seen  # type: ignore[attr-defined]
    return fake


def _verifiers(*names: str) -> list[Path]:
    return [vs.REPO_ROOT / n for n in names]


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_no_api_keys_required_and_no_network() -> None:
    reset()
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    fake = _run_mock({"verify_a.py": 0, "verify_b.py": 0})
    try:
        with Patches(_raw_run=fake):
            path = vs.generate(
                verifiers=_verifiers("verify_a.py", "verify_b.py"),
                generated_at="2026-06-10T00:00:00+00:00",
            )
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    assert_true(path == SUMMARY, f"unexpected output path: {path}")
    assert_true(SUMMARY.exists(), "summary file must be created")
    # Every dispatched command was an allowlisted local command => no network.
    assert_true(fake.seen, "expected commands to run")
    for cmd in fake.seen:
        assert_true(vs._is_allowed(cmd), f"non-allowlisted command ran: {cmd}")
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the producer")


def test_source_imports_no_network_libs() -> None:
    src = (AI_RELAY / "verifier_summary.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "import requests",
                   "import urllib", "import http.client", "socket."):
        assert_true(banned not in src, f"producer must not reference {banned!r}")


def test_allowlist_rejects_disallowed_commands() -> None:
    for bad in (["git", "push"], ["git", "status"], ["git", "commit", "-m", "x"],
                [sys.executable, "stock_bot_1h.py"], [sys.executable, "verify_x.py", "--net"],
                [sys.executable, "../evil.py"], [sys.executable, "sub/verify_x.py"],
                ["curl", "http://x"], ["rm", "-rf", "."]):
        assert_true(not vs._is_allowed(bad), f"command should be rejected: {bad}")
    for good in (["git", "status", "--short"],
                 [sys.executable, "run_analysis.py"],
                 [sys.executable, "verify_anything.py"]):
        assert_true(vs._is_allowed(good), f"command should be allowed: {good}")
    # and _run fails closed on a disallowed command (before executing it)
    code = expect_exit(lambda: vs._run(["git", "push"]))
    assert_true(code not in (0, "NO_EXIT"), f"disallowed command must fail closed, got {code}")


def test_all_green_yields_pass() -> None:
    reset()
    fake = _run_mock({"verify_a.py": 0, "verify_b.py": 0, "verify_c.py": 0})
    with Patches(_raw_run=fake):
        vs.generate(
            verifiers=_verifiers("verify_a.py", "verify_b.py", "verify_c.py"),
            generated_at="t",
        )
    text = SUMMARY.read_text(encoding="utf-8")
    assert_true("## Verdict: PASS" in text, "all-green run must report PASS")
    assert_true("- Passed: 3/3" in text, "pass count wrong")
    assert_true("- Failed: 0" in text, "fail count wrong")
    assert_true("- exit code: 0 (OK)" in text, "run_analysis OK note missing")


def test_failing_verifier_is_named_and_forces_fail() -> None:
    reset()
    fake = _run_mock({"verify_a.py": 0, "verify_bad.py": 1, "verify_c.py": 0})
    with Patches(_raw_run=fake):
        vs.generate(
            verifiers=_verifiers("verify_a.py", "verify_bad.py", "verify_c.py"),
            generated_at="t",
        )
    text = SUMMARY.read_text(encoding="utf-8")
    assert_true("## Verdict: FAIL" in text, "a failing verifier must force FAIL")
    assert_true("- Passed: 2/3" in text, "pass count wrong on failure")
    assert_true("- Failed: 1" in text, "fail count wrong on failure")
    # the failure is named with its rc, never hidden
    assert_true("verify_bad.py (rc=1)" in text, "failed verifier must be named with rc")


def test_run_analysis_failure_forces_fail() -> None:
    reset()
    # all verifiers pass, but run_analysis exits non-zero -> verdict must be FAIL
    fake = _run_mock({"verify_a.py": 0, "run_analysis.py": 2})
    with Patches(_raw_run=fake):
        vs.generate(verifiers=_verifiers("verify_a.py"), generated_at="t")
    text = SUMMARY.read_text(encoding="utf-8")
    assert_true("## Verdict: FAIL" in text, "non-zero run_analysis must force FAIL")
    assert_true("- exit code: 2 (FAILED)" in text, "run_analysis failure note missing")


def test_git_status_folded_in() -> None:
    reset()
    fake = _run_mock({"verify_a.py": 0}, status_out=" M PROJECT_STATUS.md\n")
    with Patches(_raw_run=fake):
        vs.generate(verifiers=_verifiers("verify_a.py"), generated_at="t")
    text = SUMMARY.read_text(encoding="utf-8")
    assert_true("## git status --short" in text, "git status section missing")
    assert_true("PROJECT_STATUS.md" in text, "git status content not folded in")

    # clean tree -> friendly note
    reset()
    with Patches(_raw_run=_run_mock({"verify_a.py": 0}, status_out="")):
        vs.generate(verifiers=_verifiers("verify_a.py"), generated_at="t")
    assert_true("(working tree clean)" in SUMMARY.read_text(encoding="utf-8"),
                "clean tree note missing")


def test_output_only_under_tasks_and_gitignored() -> None:
    assert_true(SUMMARY.parent == TASKS, "summary must live under ai_relay/tasks/")
    assert_true(SUMMARY.name == "verifier_summary.md", "unexpected summary filename")
    assert_true(SUMMARY.parent.name == "tasks" and SUMMARY.parent.parent.name == "ai_relay",
                "summary path is not ai_relay/tasks/verifier_summary.md")
    rc = subprocess.run(
        ["git", "check-ignore", "-q", "ai_relay/tasks/verifier_summary.md"],
        cwd=str(ROOT),
    ).returncode
    assert_true(rc == 0, "ai_relay/tasks/verifier_summary.md must be gitignored")


def test_no_production_source_modified() -> None:
    reset()
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        ROOT / "bot_config.py",
        ROOT / "live_gates.py",
        AI_RELAY / "api_bridge.py",
        AI_RELAY / "review_packet.py",
        AI_RELAY / "verifier_summary.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    with Patches(_raw_run=_run_mock({"verify_a.py": 0})):
        vs.generate(verifiers=_verifiers("verify_a.py"), generated_at="t")
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def test_review_packet_can_fold_produced_summary() -> None:
    """review_packet.py must be able to fold the produced .md summary in."""
    reset()
    # produce a real summary file (subprocess mocked for controlled content)
    with Patches(_raw_run=_run_mock({"verify_a.py": 0})):
        produced = vs.generate(verifiers=_verifiers("verify_a.py"), generated_at="t")
    assert_true(produced.exists(), "summary not produced")

    # hand the produced summary path to the (real, read-only) packet generator
    packet = rp.generate(verifier_summary_path=produced)
    assert_true(packet == rp.PACKET and rp.PACKET.exists(), "packet not written")
    packet_text = rp.PACKET.read_text(encoding="utf-8")
    assert_true("AI Relay Verifier Summary" in packet_text,
                "produced verifier summary was not folded into the review packet")
    assert_true("## Verdict: PASS" in packet_text,
                "verdict line missing from folded summary")
    reset()


def main() -> None:
    tests = [
        test_no_api_keys_required_and_no_network,
        test_source_imports_no_network_libs,
        test_allowlist_rejects_disallowed_commands,
        test_all_green_yields_pass,
        test_failing_verifier_is_named_and_forces_fail,
        test_run_analysis_failure_forces_fail,
        test_git_status_folded_in,
        test_output_only_under_tasks_and_gitignored,
        test_no_production_source_modified,
        test_review_packet_can_fold_produced_summary,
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
