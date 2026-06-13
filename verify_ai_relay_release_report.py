"""
Verifier for ai_relay/release_report.py.

Proves, with mocked read-only git and NO network/keys, that the release report is
a safe, read-only summary:

  1. it builds a report from synthetic relay task files + (mocked) git state
  2. missing optional inputs are reported explicitly, not silently hidden
  3. STOP.lock presence is reported, and push-ready flips to NO when it is present
  4. push-ready is YES on PASS + clean, UNKNOWN with no verifier evidence, NO on
     a blocking condition
  5. only read-only git commands are ever run; anything else fails closed
  6. no API keys are read; no OpenAI/Anthropic import; no network
  7. the only file written is ai_relay/tasks/release_report.md
  8. running the verifier modifies no production source file

Git is mocked via release_report._raw_run; STOP.lock state is snapshotted and
restored so a real safety stop is never clobbered.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import release_report as rr  # noqa: E402


REPORT = rr.REPORT
TASKS = rr.TASKS
STOP_LOCK = rr.STOP_LOCK
VERIFIER_SUMMARY = rr.VERIFIER_SUMMARY
PIPELINE_STATUS = rr.PIPELINE_STATUS


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    for p in (REPORT, VERIFIER_SUMMARY, PIPELINE_STATUS):
        p.unlink(missing_ok=True)


def expect_exit(fn) -> object:
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return "NO_EXIT"


class Patches:
    def __init__(self, **overrides):
        self._overrides = overrides
        self._original: dict[str, object] = {}

    def __enter__(self):
        for name, value in self._overrides.items():
            self._original[name] = getattr(rr, name)
            setattr(rr, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self._original.items():
            setattr(rr, name, value)
        return False


def _git_mock(mapping: dict[tuple, str]):
    seen: list[list[str]] = []

    def fake(cmd, **kwargs):
        seen.append(list(cmd))
        key = tuple(cmd[1:])  # drop leading "git"
        # ls-files with a path arg -> match on the verb only
        stdout = mapping.get(key, mapping.get((key[0],), ""))
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    fake.seen = seen  # type: ignore[attr-defined]
    return fake


def _base_git() -> dict[tuple, str]:
    return {
        ("status", "--short"): "",
        ("log", "--oneline", "-5"):
            "5a56902 Add show-action / show-pipeline to read-only relay operator\n"
            "fd8a5fa Add AI relay read-only operator helper\n",
        ("ls-files",): "ai_relay/release_report.py\nai_relay/relay_operator.py\n"
                       "ai_relay/tasks/release_report.md\nai_relay/README.md\n",
    }


import contextlib  # noqa: E402


@contextlib.contextmanager
def stop_lock_state(present: bool):
    had = STOP_LOCK.exists()
    original = STOP_LOCK.read_text(encoding="utf-8") if had else None
    try:
        if present and not STOP_LOCK.exists():
            STOP_LOCK.write_text("synthetic test lock\n", encoding="utf-8")
        if not present and STOP_LOCK.exists():
            STOP_LOCK.unlink()
        yield
    finally:
        if had:
            STOP_LOCK.write_text(original or "", encoding="utf-8")
        else:
            STOP_LOCK.unlink(missing_ok=True)


def write_vs(verdict: str = "PASS", passed: str = "43/43") -> None:
    VERIFIER_SUMMARY.write_text(
        f"# AI Relay Verifier Summary\n\n## Verdict: {verdict}\n\n"
        f"## Verifiers\n- Passed: {passed}\n- Failed: 0\n",
        encoding="utf-8",
    )


def write_pipeline(overall: str = "OK") -> None:
    PIPELINE_STATUS.write_text(
        f"# AI Relay — Pipeline Status\n\n**Overall: {overall}**\n"
        "**Effective verdict: GREEN**\n",
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_report_builds_with_synthetic_state() -> None:
    reset()
    write_vs()
    write_pipeline()
    with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(False):
        path = rr.generate(generated_at="2026-06-13T00:00:00+00:00")
    assert_true(path == REPORT and REPORT.exists(), "report must be written")
    out = REPORT.read_text(encoding="utf-8")
    for header in ("# AI Relay — Release Report", "## STOP.lock", "## Verifier summary",
                   "## Latest pipeline status", "## git status --short",
                   "## recent commits", "## tracked relay components"):
        assert_true(header in out, f"report missing section: {header}")
    assert_true("verdict: PASS" in out and "passed: 43/43" in out, "verifier facts missing")
    assert_true("5a56902" in out, "recent commits missing")
    assert_true("ai_relay/release_report.py" in out, "relay components missing")
    assert_true("ai_relay/tasks/release_report.md" not in out.split("tracked relay components")[1],
                "gitignored task outputs must not be listed as components")
    reset()


def test_missing_optionals_reported_explicitly() -> None:
    reset()  # no verifier summary, no pipeline status
    with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(False):
        rr.generate(generated_at="t")
    out = REPORT.read_text(encoding="utf-8")
    assert_true("verifier_summary.md not present" in out, "missing verifier summary must be explicit")
    assert_true("relay_pipeline_status.md not present" in out, "missing pipeline status must be explicit")
    assert_true("Push-ready: UNKNOWN" in out, "no verifier evidence should yield UNKNOWN")
    reset()


def test_stop_lock_present_blocks_push_ready() -> None:
    reset()
    write_vs(verdict="PASS")
    with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(True):
        rr.generate(generated_at="t")
        assert_true(STOP_LOCK.exists(), "report must not remove STOP.lock")
    out = REPORT.read_text(encoding="utf-8")
    assert_true("STOP.lock" in out and "PRESENT" in out, "STOP.lock presence must be reported")
    assert_true("Push-ready: NO" in out, "STOP.lock present must force push-ready NO")
    reset()


def test_push_ready_yes_and_no_and_unknown() -> None:
    # YES: PASS verdict, clean, no STOP.lock
    reset()
    write_vs(verdict="PASS")
    write_pipeline(overall="OK")
    with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(False):
        rr.generate(generated_at="t")
    assert_true("Push-ready: YES" in REPORT.read_text(encoding="utf-8"), "PASS+clean should be YES")

    # NO: verifier FAIL
    reset()
    write_vs(verdict="FAIL")
    with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(False):
        rr.generate(generated_at="t")
    assert_true("Push-ready: NO" in REPORT.read_text(encoding="utf-8"), "FAIL verdict should be NO")

    # UNKNOWN: no verifier summary
    reset()
    with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(False):
        rr.generate(generated_at="t")
    assert_true("Push-ready: UNKNOWN" in REPORT.read_text(encoding="utf-8"), "no evidence should be UNKNOWN")
    reset()


def test_only_readonly_git_allowed() -> None:
    for bad in (["git", "push"], ["git", "commit", "-m", "x"], ["git", "add", "."],
                ["rm", "-rf", "."], ["python", "x.py"]):
        assert_true(not rr._is_allowed(bad), f"command should be rejected: {bad}")
    for good in (["git", "status", "--short"], ["git", "log", "--oneline", "-5"],
                 ["git", "ls-files", "ai_relay"]):
        assert_true(rr._is_allowed(good), f"read-only git should be allowed: {good}")
    code = expect_exit(lambda: rr._run_git(["push"]))
    assert_true(code not in (0, "NO_EXIT"), f"disallowed git verb must fail closed, got {code}")


def test_no_api_keys_no_model_no_network() -> None:
    reset()
    write_vs()
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    try:
        with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(False):
            rr.generate(generated_at="t")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the report generator")
    src = (AI_RELAY / "release_report.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "OPENAI_API_KEY",
                   "ANTHROPIC_API_KEY", "import requests", "import urllib",
                   "import http.client", "socket."):
        assert_true(banned not in src, f"report generator must not reference {banned!r}")
    reset()


def test_writes_only_release_report() -> None:
    reset()
    write_vs()
    before = sorted(p.name for p in TASKS.iterdir())
    with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(False):
        path = rr.generate(generated_at="t")
    assert_true(path.parent == TASKS and path.name == "release_report.md",
                "output must be ai_relay/tasks/release_report.md")
    after = sorted(p.name for p in TASKS.iterdir())
    # only release_report.md is newly added vs. before
    new = set(after) - set(before)
    assert_true(new == {"release_report.md"}, f"unexpected new files: {new}")
    reset()


def test_no_production_source_modified() -> None:
    reset()
    write_vs()
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "review_packet.py",
        AI_RELAY / "release_report.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    with Patches(_raw_run=_git_mock(_base_git())), stop_lock_state(False):
        rr.generate(generated_at="t")
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def main() -> None:
    tests = [
        test_report_builds_with_synthetic_state,
        test_missing_optionals_reported_explicitly,
        test_stop_lock_present_blocks_push_ready,
        test_push_ready_yes_and_no_and_unknown,
        test_only_readonly_git_allowed,
        test_no_api_keys_no_model_no_network,
        test_writes_only_release_report,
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
