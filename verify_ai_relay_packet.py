"""
Verifier for ai_relay/review_packet.py.

Proves, with mocks and NO network, that the review-packet generator is a safe,
read-only, GREEN tool:

  1. it runs without network and without any API keys in the environment
  2. it builds the packet from git status / diff --stat / diff --check /
     recent commits, and those sections appear in the output
  3. `git diff --check` results are surfaced (both the clean and the
     issues-found cases) without fail-closing the generator
  4. optional verifier / run_analysis summaries are folded in when present and
     marked "not available" when absent
  5. the only file written is ai_relay/tasks/review_packet.md, and that path is
     gitignored (runtime files stay out of version control)
  6. only read-only git commands are ever run; anything else fails closed
  7. running the verifier modifies no production source file
  8. an end-to-end run against the real (read-only) git works and never raises

Real git is mocked for the controlled-content tests via review_packet._raw_run;
one end-to-end test uses real read-only git to prove the happy path.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import review_packet as rp  # noqa: E402


PACKET = rp.PACKET
TASKS = rp.TASKS


# --------------------------------------------------------------------------- #
# tiny test harness (mirrors verify_ai_api_bridge.py style)
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    PACKET.unlink(missing_ok=True)
    for opt in (rp.DEFAULT_VERIFIER_SUMMARY, rp.DEFAULT_RUN_ANALYSIS_SUMMARY):
        opt.unlink(missing_ok=True)


def expect_exit(fn) -> object:
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return "NO_EXIT"


class Patches:
    """Set review_packet attributes, restore on exit."""

    def __init__(self, **overrides):
        self._overrides = overrides
        self._original: dict[str, object] = {}

    def __enter__(self):
        for name, value in self._overrides.items():
            self._original[name] = getattr(rp, name)
            setattr(rp, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self._original.items():
            setattr(rp, name, value)
        return False


def _git_mock(mapping: dict[tuple, str], rc: dict[tuple, int] | None = None):
    """Return a _raw_run replacement that answers from a {args-tuple: stdout} map.

    Records every command it sees so callers can assert only git was run.
    """
    rc = rc or {}
    seen: list[list[str]] = []

    def fake(cmd, **kwargs):
        seen.append(list(cmd))
        key = tuple(cmd[1:])  # drop leading "git"
        stdout = mapping.get(key, "")
        code = rc.get(key, 0)
        return subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr="")

    fake.seen = seen  # type: ignore[attr-defined]
    return fake


# Canonical mocked git answers used by several tests.
def _base_mapping() -> dict[tuple, str]:
    return {
        ("status", "--short"): " M PROJECT_STATUS.md\n?? newfile.py\n",
        ("diff", "--stat"): " PROJECT_STATUS.md | 2 +-\n 1 file changed\n",
        ("diff", "--check"): "",
        ("log", "--oneline", "-3"):
            "afa94fd Add journal append-schema contract verifier\n"
            "0a6c190 Add closed_trades schema-migration regression verifier\n"
            "d06a138 Add position divergence regression verifier\n",
    }


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_no_api_keys_required_and_no_network() -> None:
    reset()
    # Remove any API keys to prove they are never required.
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    fake = _git_mock(_base_mapping())
    try:
        with Patches(_raw_run=fake):
            path = rp.generate(generated_at="2026-06-09T00:00:00+00:00")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    assert_true(path == PACKET, f"unexpected output path: {path}")
    assert_true(PACKET.exists(), "packet file must be created")
    # Every command run was a read-only git query => no network was contacted.
    assert_true(fake.seen, "expected git queries to run")
    for cmd in fake.seen:
        assert_true(rp._is_allowed(cmd), f"non-allowlisted command ran: {cmd}")
    # No network client libs were imported by the generator.
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the packet generator")


def test_source_imports_no_network_libs() -> None:
    src = (AI_RELAY / "review_packet.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "import requests",
                   "import urllib", "import http.client", "socket."):
        assert_true(banned not in src, f"packet generator must not reference {banned!r}")


def test_packet_includes_all_git_sections() -> None:
    reset()
    fake = _git_mock(_base_mapping())
    with Patches(_raw_run=fake):
        rp.generate(generated_at="2026-06-09T00:00:00+00:00")
    text = PACKET.read_text(encoding="utf-8")

    # section headers present
    for header in ("## git status --short", "## git diff --stat",
                   "## git diff --check", "## recent commits (git log --oneline -3)"):
        assert_true(header in text, f"missing section: {header}")
    # actual captured content folded in
    assert_true("PROJECT_STATUS.md" in text, "status content missing from packet")
    assert_true("1 file changed" in text, "diff --stat content missing from packet")
    assert_true("afa94fd" in text, "recent commit content missing from packet")


def test_diff_check_clean_and_dirty() -> None:
    # clean case -> friendly "clean" note
    reset()
    with Patches(_raw_run=_git_mock(_base_mapping())):
        rp.generate(generated_at="t")
    assert_true("clean (no whitespace" in PACKET.read_text(encoding="utf-8"),
                "clean diff --check should be reported as clean")

    # issues-found case -> nonzero rc + output surfaced, generator does NOT fail
    reset()
    mp = _base_mapping()
    key = ("diff", "--check")
    mp[key] = "README.md:5: trailing whitespace.\n"
    with Patches(_raw_run=_git_mock(mp, rc={key: 1})):
        rp.generate(generated_at="t")
    out = PACKET.read_text(encoding="utf-8")
    assert_true("trailing whitespace" in out, "diff --check issues must be surfaced")


def test_optional_summaries_present_and_absent() -> None:
    # absent -> "not available" notes
    reset()
    with Patches(_raw_run=_git_mock(_base_mapping())):
        rp.generate(generated_at="t")
    out = PACKET.read_text(encoding="utf-8")
    assert_true("(verifier summary not available)" in out, "missing verifier-absent note")
    assert_true("(run_analysis summary not available)" in out, "missing run_analysis-absent note")

    # present -> folded in
    reset()
    rp.DEFAULT_VERIFIER_SUMMARY.write_text("ALL 35 VERIFIERS PASS", encoding="utf-8")
    rp.DEFAULT_RUN_ANALYSIS_SUMMARY.write_text("done - 4 suggestions", encoding="utf-8")
    try:
        with Patches(_raw_run=_git_mock(_base_mapping())):
            rp.generate(generated_at="t")
        out = PACKET.read_text(encoding="utf-8")
        assert_true("ALL 35 VERIFIERS PASS" in out, "verifier summary not folded in")
        assert_true("done - 4 suggestions" in out, "run_analysis summary not folded in")
    finally:
        reset()


def test_output_only_under_tasks_and_gitignored() -> None:
    # path is fixed under ai_relay/tasks/
    assert_true(PACKET.parent == TASKS, "packet must live under ai_relay/tasks/")
    assert_true(PACKET.name == "review_packet.md", "unexpected packet filename")
    assert_true(PACKET.parent.name == "tasks" and PACKET.parent.parent.name == "ai_relay",
                "packet path is not ai_relay/tasks/review_packet.md")
    # and that path is gitignored (runtime files stay out of version control)
    rc = subprocess.run(
        ["git", "check-ignore", "-q", "ai_relay/tasks/review_packet.md"],
        cwd=str(ROOT),
    ).returncode
    assert_true(rc == 0, "ai_relay/tasks/review_packet.md must be gitignored")


def test_allowlist_rejects_non_readonly_git() -> None:
    for bad in (["git", "push"], ["git", "commit", "-m", "x"], ["git", "add", "."],
                ["rm", "-rf", "."], ["python", "anything.py"]):
        assert_true(not rp._is_allowed(bad), f"command should be rejected: {bad}")
    # and _run_git fails closed on a disallowed verb
    code = expect_exit(lambda: rp._run_git(["push"]))
    assert_true(code not in (0, "NO_EXIT"), f"disallowed git verb must fail closed, got {code}")


def test_no_production_source_modified() -> None:
    reset()
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "api_bridge.py",
        AI_RELAY / "review_packet.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    with Patches(_raw_run=_git_mock(_base_mapping())):
        rp.generate(generated_at="t")
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def test_end_to_end_real_readonly_git() -> None:
    """No mock: prove the happy path works against the real repo, read-only."""
    reset()
    path = rp.generate()  # real git status/diff/log, real optional-file checks
    assert_true(path == PACKET and PACKET.exists(), "real-git packet not written")
    text = PACKET.read_text(encoding="utf-8")
    for header in ("# AI Relay Review Packet", "## git status --short",
                   "## git diff --check", "## recent commits (git log --oneline -3)"):
        assert_true(header in text, f"real-git packet missing section: {header}")
    reset()


def main() -> None:
    tests = [
        test_no_api_keys_required_and_no_network,
        test_source_imports_no_network_libs,
        test_packet_includes_all_git_sections,
        test_diff_check_clean_and_dirty,
        test_optional_summaries_present_and_absent,
        test_output_only_under_tasks_and_gitignored,
        test_allowlist_rejects_non_readonly_git,
        test_no_production_source_modified,
        test_end_to_end_real_readonly_git,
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
