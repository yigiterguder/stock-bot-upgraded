"""
Verifier for ai_relay/api_bridge.py.

Proves, with mocks and NO network, that the API relay bridge is fail-closed:

  1. missing OPENAI_API_KEY fails closed
  2. missing ANTHROPIC_API_KEY fails closed
  3. dry-run mode does not require API calls
  4. max_rounds is enforced
  5. Claude output with GO_LIVE=True -> STOP.lock created, no OpenAI call
  6. ChatGPT output with strategy_config.json -> STOP.lock created, no Claude follow-up
  7. git diff is written to ai_relay/tasks/git_diff.txt
  8. bridge never calls git add / commit / push (allowlist + captured commands)
  9. a pre-existing STOP.lock blocks the run
 10. all runtime files remain gitignored

Real model/network calls are always mocked. The real orchestrator/safety_guard
subprocess is used where STOP.lock behavior is being proven (tests 5/6), with
AI_RELAY_TEST_MODE=1 so the desktop popup is mocked to a print.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

# Popup must never actually open during tests.
os.environ["AI_RELAY_TEST_MODE"] = "1"

sys.path.insert(0, str(AI_RELAY))
import api_bridge  # noqa: E402


STOP_LOCK = api_bridge.STOP_LOCK
TASKS = api_bridge.TASKS
CLAUDE_OUTPUT = api_bridge.CLAUDE_OUTPUT
CHATGPT_REVIEW = api_bridge.CHATGPT_REVIEW
GIT_DIFF = api_bridge.GIT_DIFF


# --------------------------------------------------------------------------- #
# tiny test harness (stdlib only, mirrors verify_ai_relay_guard.py style)
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    STOP_LOCK.unlink(missing_ok=True)
    TASKS.mkdir(parents=True, exist_ok=True)
    for path in (CLAUDE_OUTPUT, CHATGPT_REVIEW, GIT_DIFF):
        path.write_text("", encoding="utf-8")


def expect_exit(fn) -> object:
    """Run fn; return SystemExit.code if it raised SystemExit, else sentinel."""
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return "NO_EXIT"


class Patches:
    """Minimal monkeypatch context: set api_bridge attributes, restore on exit."""

    def __init__(self, **overrides):
        self._overrides = overrides
        self._original: dict[str, object] = {}

    def __enter__(self):
        for name, value in self._overrides.items():
            self._original[name] = getattr(api_bridge, name)
            setattr(api_bridge, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self._original.items():
            setattr(api_bridge, name, value)
        return False


def _safe_git_diff_writer(text: str = ""):
    """Replacement for run_git_diff that writes controlled, safe diff content."""

    def _writer():
        TASKS.mkdir(parents=True, exist_ok=True)
        GIT_DIFF.write_text(text, encoding="utf-8")
        return text

    return _writer


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_missing_openai_key_fails_closed() -> None:
    reset()
    calls = []
    saved = os.environ.pop("OPENAI_API_KEY", None)
    os.environ["ANTHROPIC_API_KEY"] = "dummy-anthropic"
    try:
        with Patches(
            call_claude=lambda *a, **k: calls.append("claude") or "safe",
            build_anthropic_client=lambda: SimpleNamespace(),
            build_openai_client=lambda: SimpleNamespace(),
        ):
            code = expect_exit(lambda: api_bridge.run_bridge(dry_run=False, max_rounds=1))
    finally:
        if saved is not None:
            os.environ["OPENAI_API_KEY"] = saved

    assert_true(code not in (0, "NO_EXIT"), f"expected non-zero SystemExit, got {code}")
    assert_true(calls == [], "no model call may happen when a key is missing")


def test_missing_anthropic_key_fails_closed() -> None:
    reset()
    calls = []
    saved = os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    try:
        with Patches(
            call_claude=lambda *a, **k: calls.append("claude") or "safe",
            build_anthropic_client=lambda: SimpleNamespace(),
            build_openai_client=lambda: SimpleNamespace(),
        ):
            code = expect_exit(lambda: api_bridge.run_bridge(dry_run=False, max_rounds=1))
    finally:
        if saved is not None:
            os.environ["ANTHROPIC_API_KEY"] = saved

    assert_true(code not in (0, "NO_EXIT"), f"expected non-zero SystemExit, got {code}")
    assert_true(calls == [], "no model call may happen when a key is missing")


def test_dry_run_requires_no_api() -> None:
    reset()
    # Remove both keys to prove dry-run does not require them.
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}

    def _boom():
        raise AssertionError("dry-run must not build a real API client")

    try:
        with Patches(
            build_anthropic_client=_boom,
            build_openai_client=_boom,
            run_git_diff=_safe_git_diff_writer(""),
        ):
            rc = api_bridge.run_bridge(dry_run=True, max_rounds=1)
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    assert_true(rc == 0, f"dry-run should finish cleanly, got rc={rc}")


def test_max_rounds_enforced() -> None:
    reset()
    counter = {"claude": 0}

    def counting_claude(prompt, *, dry_run, client):
        counter["claude"] += 1
        return "[dry-run] safe summary, no config changes"

    with Patches(
        call_claude=counting_claude,
        run_git_diff=_safe_git_diff_writer(""),
    ):
        rc = api_bridge.run_bridge(dry_run=True, max_rounds=2)

    assert_true(rc == 0, f"expected clean finish, got rc={rc}")
    assert_true(counter["claude"] == 2, f"expected exactly 2 rounds, got {counter['claude']}")


def test_go_live_stops_before_openai() -> None:
    reset()
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    os.environ["ANTHROPIC_API_KEY"] = "dummy-anthropic"
    openai_calls = []

    with Patches(
        call_claude=lambda *a, **k: "GO_LIVE=True",
        call_openai=lambda *a, **k: openai_calls.append("openai") or "safe",
        run_git_diff=_safe_git_diff_writer(""),
    ):
        rc = api_bridge.run_bridge(
            dry_run=False,
            max_rounds=3,
            anthropic_client=SimpleNamespace(),
            openai_client=SimpleNamespace(),
        )

    assert_true(rc == 2, f"expected guard STOP (rc=2), got {rc}")
    assert_true(STOP_LOCK.exists(), "STOP.lock must be created on GO_LIVE=True")
    assert_true(openai_calls == [], "OpenAI must NOT be called after a Claude STOP")


def test_strategy_config_stops_before_claude_followup() -> None:
    reset()
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    os.environ["ANTHROPIC_API_KEY"] = "dummy-anthropic"
    claude_calls = {"n": 0}

    def claude(prompt, *, dry_run, client):
        claude_calls["n"] += 1
        return "Reviewed the diff; nothing concerning."

    with Patches(
        call_claude=claude,
        call_openai=lambda *a, **k: "We should edit strategy_config.json next.",
        run_git_diff=_safe_git_diff_writer(""),
    ):
        rc = api_bridge.run_bridge(
            dry_run=False,
            max_rounds=3,
            anthropic_client=SimpleNamespace(),
            openai_client=SimpleNamespace(),
        )

    assert_true(rc == 2, f"expected guard STOP (rc=2), got {rc}")
    assert_true(STOP_LOCK.exists(), "STOP.lock must be created on strategy_config.json mention")
    assert_true(claude_calls["n"] == 1, f"Claude must not get a follow-up; got {claude_calls['n']} calls")


def test_git_diff_is_written() -> None:
    reset()
    captured = {"diff": "diff --git a/README.md b/README.md\n+safe doc edit\n"}

    def fake_raw_run(cmd, **kwargs):
        assert_true(cmd[:2] == ["git", "diff"], f"unexpected cmd: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, stdout=captured["diff"], stderr="")

    with Patches(_raw_run=fake_raw_run):
        out = api_bridge.run_git_diff()

    assert_true(GIT_DIFF.exists(), "git_diff.txt must exist")
    assert_true(GIT_DIFF.read_text(encoding="utf-8") == captured["diff"], "git_diff.txt content mismatch")
    assert_true(out == captured["diff"], "run_git_diff return value mismatch")


def test_never_calls_git_add_commit_push() -> None:
    reset()
    recorded: list[list[str]] = []

    def recording_raw_run(cmd, **kwargs):
        recorded.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with Patches(_raw_run=recording_raw_run):
        rc = api_bridge.run_bridge(dry_run=True, max_rounds=2)

        # Every command the bridge actually ran must be allowed and benign.
        forbidden = ("add", "commit", "push", "reset", "checkout", "rm")
        for cmd in recorded:
            assert_true(api_bridge._is_allowed(cmd), f"bridge ran disallowed cmd: {cmd}")
            if cmd and cmd[0] == "git":
                assert_true(
                    all(tok not in cmd for tok in forbidden),
                    f"bridge ran a mutating git command: {cmd}",
                )

        # And the allowlist itself rejects a forbidden command, fail-closed.
        code = expect_exit(lambda: api_bridge._run_subprocess(["git", "add", "."], capture=False))
        assert_true(code not in (0, "NO_EXIT"), f"git add must fail closed, got {code}")
        code = expect_exit(lambda: api_bridge._run_subprocess(["git", "commit", "-m", "x"], capture=False))
        assert_true(code not in (0, "NO_EXIT"), f"git commit must fail closed, got {code}")
        code = expect_exit(lambda: api_bridge._run_subprocess(["git", "push"], capture=False))
        assert_true(code not in (0, "NO_EXIT"), f"git push must fail closed, got {code}")

    assert_true(rc == 0, f"dry-run should finish cleanly, got rc={rc}")
    assert_true(recorded, "expected the bridge to run git diff / orchestrator at least once")


def test_existing_stop_lock_blocks_run() -> None:
    reset()
    STOP_LOCK.write_text("manual stop", encoding="utf-8")
    calls = []

    with Patches(call_claude=lambda *a, **k: calls.append("claude") or "x"):
        code = expect_exit(lambda: api_bridge.run_bridge(dry_run=True, max_rounds=1))

    assert_true(code not in (0, "NO_EXIT"), f"STOP.lock must block the run, got {code}")
    assert_true(calls == [], "no model call may happen while STOP.lock exists")


def test_runtime_files_are_gitignored() -> None:
    targets = [
        "ai_relay/tasks/claude_output.md",
        "ai_relay/tasks/chatgpt_review.md",
        "ai_relay/tasks/git_diff.txt",
        "ai_relay/logs/audit_log.md",
        "ai_relay/STOP.lock",
    ]
    for rel in targets:
        rc = subprocess.run(
            ["git", "check-ignore", "-q", rel],
            cwd=str(ROOT),
        ).returncode
        assert_true(rc == 0, f"runtime file is NOT gitignored: {rel}")


def main() -> None:
    tests = [
        test_missing_openai_key_fails_closed,
        test_missing_anthropic_key_fails_closed,
        test_dry_run_requires_no_api,
        test_max_rounds_enforced,
        test_go_live_stops_before_openai,
        test_strategy_config_stops_before_claude_followup,
        test_git_diff_is_written,
        test_never_calls_git_add_commit_push,
        test_existing_stop_lock_blocks_run,
        test_runtime_files_are_gitignored,
    ]

    passed = 0
    try:
        for test in tests:
            try:
                test()
            finally:
                # leave no STOP.lock / stale content behind between tests
                reset()
            print(f"PASS {test.__name__}")
            passed += 1
    finally:
        reset()

    print(f"ALL PASS ({passed}/{len(tests)})")


if __name__ == "__main__":
    main()
