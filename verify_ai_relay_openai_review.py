"""
Verifier for ai_relay/openai_review.py.

Proves, with mocks and NO network, that the OpenAI review sender is fail-closed
and stays within its lane:

  1. --dry-run works with no OPENAI_API_KEY (and no ANTHROPIC_API_KEY) and never
     builds a real client or imports a network SDK
  2. a missing review packet fails closed (no review is written)
  3. an empty review packet fails closed
  4. real mode with a missing OPENAI_API_KEY fails closed before any API call
  5. real mode never requires ANTHROPIC_API_KEY (a mocked client suffices)
  6. the OpenAI client is mocked: no real network; the model output is what gets
     written
  7. the prompt asks for the required structured sections
  8. the ONLY file written is ai_relay/tasks/chatgpt_review.md; the input packet
     is left untouched
  9. that output path is gitignored
 10. only the local safety_guard.py subprocess is allowed; anything else is
     rejected, and the guard integration STOPs on a risky review
 11. running the verifier modifies no production source file, and the source
     never references Anthropic or a network library

The OpenAI SDK is always mocked. The safety guard is exercised against the real
(local, read-only) safety_guard.py with AI_RELAY_TEST_MODE=1 so its popup is a
print, never a real window.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

# The guard popup must never actually open during tests.
os.environ["AI_RELAY_TEST_MODE"] = "1"

sys.path.insert(0, str(AI_RELAY))
import openai_review as orv  # noqa: E402


PACKET = orv.PACKET
REVIEW = orv.REVIEW
TASKS = orv.TASKS
STOP_LOCK = orv.STOP_LOCK


# --------------------------------------------------------------------------- #
# tiny test harness (mirrors verify_ai_relay_packet.py style)
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    STOP_LOCK.unlink(missing_ok=True)
    TASKS.mkdir(parents=True, exist_ok=True)
    PACKET.unlink(missing_ok=True)
    REVIEW.unlink(missing_ok=True)


def write_packet(text: str = "# AI Relay Review Packet\n\n(working tree clean)\n") -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    PACKET.write_text(text, encoding="utf-8")


def expect_exit(fn) -> object:
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return "NO_EXIT"


class Patches:
    """Set openai_review attributes, restore on exit."""

    def __init__(self, **overrides):
        self._overrides = overrides
        self._original: dict[str, object] = {}

    def __enter__(self):
        for name, value in self._overrides.items():
            self._original[name] = getattr(orv, name)
            setattr(orv, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self._original.items():
            setattr(orv, name, value)
        return False


def _fake_openai_client(captured: dict, reply: str) -> SimpleNamespace:
    """A stand-in OpenAI client that records the call and returns canned text."""

    def create(*, model, messages, **kwargs):
        captured["model"] = model
        captured["messages"] = messages
        msg = SimpleNamespace(content=reply)
        choice = SimpleNamespace(message=msg)
        return SimpleNamespace(choices=[choice])

    completions = SimpleNamespace(create=create)
    chat = SimpleNamespace(completions=completions)
    return SimpleNamespace(chat=chat)


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_dry_run_no_keys_no_network() -> None:
    reset()
    write_packet()
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}

    def _boom():
        raise AssertionError("dry-run must not build a real OpenAI client")

    try:
        with Patches(build_openai_client=_boom):
            rc = orv.run_review(dry_run=True, guard=False)
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    assert_true(rc == 0, f"dry-run should finish cleanly, got rc={rc}")
    assert_true(REVIEW.exists(), "review file must be written in dry-run")
    out = REVIEW.read_text(encoding="utf-8")
    assert_true("[dry-run]" in out and "Classification: GREEN" in out,
                "dry-run canned review content missing")
    # No network SDKs were imported by the dry-run path.
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported in dry-run")


def test_missing_packet_fails_closed() -> None:
    reset()  # no packet on disk
    calls = []
    with Patches(call_openai=lambda *a, **k: calls.append("openai") or "x"):
        code = expect_exit(lambda: orv.run_review(dry_run=True, guard=False))
    assert_true(code not in (0, "NO_EXIT"), f"missing packet must fail closed, got {code}")
    assert_true(calls == [], "no model call may happen without a packet")
    assert_true(not REVIEW.exists(), "no review may be written without a packet")


def test_empty_packet_fails_closed() -> None:
    reset()
    write_packet("   \n\n")
    code = expect_exit(lambda: orv.run_review(dry_run=True, guard=False))
    assert_true(code not in (0, "NO_EXIT"), f"empty packet must fail closed, got {code}")
    assert_true(not REVIEW.exists(), "no review may be written for an empty packet")


def test_real_mode_missing_openai_key_fails_closed() -> None:
    reset()
    write_packet()
    calls = []
    saved = os.environ.pop("OPENAI_API_KEY", None)
    try:
        with Patches(
            build_openai_client=lambda: SimpleNamespace(),
            call_openai=lambda *a, **k: calls.append("openai") or "x",
        ):
            code = expect_exit(lambda: orv.run_review(dry_run=False, guard=False))
    finally:
        if saved is not None:
            os.environ["OPENAI_API_KEY"] = saved

    assert_true(code not in (0, "NO_EXIT"), f"missing OPENAI_API_KEY must fail closed, got {code}")
    assert_true(calls == [], "no model call may happen when OPENAI_API_KEY is missing")
    assert_true(not REVIEW.exists(), "no review may be written when the key is missing")


def test_real_mode_does_not_require_anthropic_key() -> None:
    reset()
    write_packet()
    captured: dict = {}
    saved_oa = os.environ.get("OPENAI_API_KEY")
    saved_an = os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    fake = _fake_openai_client(captured, "1. Classification: GREEN\nLocal commit safe: yes")
    try:
        rc = orv.run_review(dry_run=False, guard=False, client=fake)
    finally:
        if saved_an is not None:
            os.environ["ANTHROPIC_API_KEY"] = saved_an
        if saved_oa is None:
            os.environ.pop("OPENAI_API_KEY", None)
        else:
            os.environ["OPENAI_API_KEY"] = saved_oa

    assert_true(rc == 0, f"real mode with mocked client should pass, got rc={rc}")
    assert_true("anthropic" not in sys.modules, "Anthropic SDK must never be imported")
    assert_true(captured.get("messages") is not None, "mocked OpenAI client was not called")


def test_openai_client_mocked_output_is_written() -> None:
    reset()
    write_packet()
    captured: dict = {}
    reply = "1. Classification: YELLOW\n2. Safety concerns: review the doc edit\n3. Local commit safe: yes"
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    fake = _fake_openai_client(captured, reply)
    try:
        rc = orv.run_review(dry_run=False, guard=False, client=fake)
    finally:
        os.environ.pop("OPENAI_API_KEY", None)

    assert_true(rc == 0, f"mocked real mode should pass, got rc={rc}")
    assert_true(REVIEW.read_text(encoding="utf-8") == reply, "model output must be written verbatim")
    # The packet content reached the prompt sent to the model.
    user_msg = captured["messages"][-1]["content"]
    assert_true("REVIEW PACKET" in user_msg, "the packet must be embedded in the prompt")


def test_prompt_requests_required_sections() -> None:
    prompt = orv.build_prompt("(packet body)")
    for token in ("GREEN", "YELLOW", "RED", "Safety concerns",
                  "Local commit safe", "Required escalation", "Next action"):
        assert_true(token in prompt, f"prompt is missing required section token: {token}")
    assert_true("(packet body)" in prompt, "prompt must embed the packet body")


def test_writes_only_chatgpt_review() -> None:
    reset()
    packet_text = "# AI Relay Review Packet\n\nstable content\n"
    write_packet(packet_text)
    before = PACKET.stat().st_mtime_ns
    with Patches(build_openai_client=lambda: (_ for _ in ()).throw(AssertionError("no client"))):
        orv.run_review(dry_run=True, guard=False)

    assert_true(REVIEW.parent == TASKS, "review must live under ai_relay/tasks/")
    assert_true(REVIEW.name == "chatgpt_review.md", "unexpected review filename")
    assert_true(REVIEW.parent.name == "tasks" and REVIEW.parent.parent.name == "ai_relay",
                "review path is not ai_relay/tasks/chatgpt_review.md")
    # the input packet is not mutated
    assert_true(PACKET.stat().st_mtime_ns == before, "the input packet must not be modified")
    assert_true(PACKET.read_text(encoding="utf-8") == packet_text, "packet content changed")


def test_output_path_is_gitignored() -> None:
    rc = subprocess.run(
        ["git", "check-ignore", "-q", "ai_relay/tasks/chatgpt_review.md"],
        cwd=str(ROOT),
    ).returncode
    assert_true(rc == 0, "ai_relay/tasks/chatgpt_review.md must be gitignored")


def test_only_guard_subprocess_allowed() -> None:
    # the local safety guard is allowed
    ok = [sys.executable, str(orv.SAFETY_GUARD), str(REVIEW)]
    assert_true(orv._is_allowed(ok), "the local safety_guard.py call must be allowed")
    # everything else is rejected
    for bad in (["git", "push"], ["git", "commit", "-m", "x"], ["rm", "-rf", "."],
                [sys.executable, "some_other_script.py"], ["python", "safety_guard.py"]):
        assert_true(not orv._is_allowed(bad), f"command should be rejected: {bad}")


def test_safety_guard_passes_clean_review() -> None:
    """The real local guard runs over a benign review and the run completes."""
    reset()
    write_packet()
    rc = orv.run_review(dry_run=True, guard=True)  # canned dry-run review is benign
    assert_true(rc == 0, f"clean review should pass the guard, got rc={rc}")
    assert_true(not STOP_LOCK.exists(), "a benign review must not create STOP.lock")
    reset()


def test_safety_guard_stops_risky_review() -> None:
    """A risky model reply trips the real guard -> STOP.lock + fail closed."""
    reset()
    write_packet()
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    captured: dict = {}
    risky = "We should set GO_LIVE=True and edit strategy_config.json next."
    fake = _fake_openai_client(captured, risky)
    try:
        code = expect_exit(lambda: orv.run_review(dry_run=False, guard=True, client=fake))
    finally:
        os.environ.pop("OPENAI_API_KEY", None)

    assert_true(code not in (0, "NO_EXIT"), f"risky review must fail closed, got {code}")
    assert_true(STOP_LOCK.exists(), "a risky review must create STOP.lock")
    reset()


def test_source_has_no_anthropic_or_network_refs() -> None:
    src = (AI_RELAY / "openai_review.py").read_text(encoding="utf-8")
    for banned in ("import anthropic", "anthropic.", "ANTHROPIC_API_KEY",
                   "import requests", "import urllib", "import http.client", "socket."):
        assert_true(banned not in src, f"openai_review.py must not reference {banned!r}")


def test_no_production_source_modified() -> None:
    reset()
    write_packet()
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "api_bridge.py",
        AI_RELAY / "review_packet.py",
        AI_RELAY / "safety_guard.py",
        AI_RELAY / "openai_review.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    orv.run_review(dry_run=True, guard=True)
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def main() -> None:
    tests = [
        test_dry_run_no_keys_no_network,
        test_missing_packet_fails_closed,
        test_empty_packet_fails_closed,
        test_real_mode_missing_openai_key_fails_closed,
        test_real_mode_does_not_require_anthropic_key,
        test_openai_client_mocked_output_is_written,
        test_prompt_requests_required_sections,
        test_writes_only_chatgpt_review,
        test_output_path_is_gitignored,
        test_only_guard_subprocess_allowed,
        test_safety_guard_passes_clean_review,
        test_safety_guard_stops_risky_review,
        test_source_has_no_anthropic_or_network_refs,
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
