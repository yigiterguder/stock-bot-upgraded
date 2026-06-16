"""
Verifier for ai_relay/openai_plan.py.

Proves, with mocks and NO network, that the OpenAI auto-planner is fail-closed,
stays within its lane, and — the focus of this verifier — cannot be steered onto
a *hallucinated repo target*: a path the model invents that only looks GREEN but
does not correspond to any real location in the tree.

  1. --dry-run works with no OPENAI_API_KEY (and no ANTHROPIC_API_KEY) and never
     builds a real client or imports a network SDK
  2. a missing review packet fails closed (no plan written, no model call)
  3. an empty review packet fails closed
  4. real mode with a missing OPENAI_API_KEY fails closed before any API call
  5. the repo-anchoring gate (_anchor_reason / validate_repo_targets) accepts
     real existing files and new files in real directories, and rejects invented
     directories, traversal, absolute / drive-letter / UNC paths, and existing
     directories
  6. a mocked model reply proposing a hallucinated target fails closed end-to-end
     (no plan written) even though the path's *shape* would classify GREEN
  7. a mocked model reply proposing only real GREEN targets is parsed, validated,
     rendered and written
  8. a non-GREEN proposal (RED/YELLOW) and an over-broad / empty file list fail
     closed
  9. the ONLY file written is ai_relay/tasks/openai_plan.md; the input packet is
     left untouched, and that output path is gitignored
 10. only the local safety_guard.py subprocess is allowed; anything else rejected
 11. running the verifier modifies no production source file, and the source
     never references Anthropic or a network library

The OpenAI SDK is always mocked. The safety guard is exercised against the real
(local, read-only) safety_guard.py with AI_RELAY_TEST_MODE=1.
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
import openai_plan as op  # noqa: E402


PACKET = op.PACKET
PLAN = op.PLAN
TASKS = op.TASKS
STOP_LOCK = op.STOP_LOCK


# --------------------------------------------------------------------------- #
# tiny test harness (mirrors verify_ai_relay_openai_review.py style)
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    STOP_LOCK.unlink(missing_ok=True)
    TASKS.mkdir(parents=True, exist_ok=True)
    PACKET.unlink(missing_ok=True)
    PLAN.unlink(missing_ok=True)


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
    """Set openai_plan attributes, restore on exit."""

    def __init__(self, **overrides):
        self._overrides = overrides
        self._original: dict[str, object] = {}

    def __enter__(self):
        for name, value in self._overrides.items():
            self._original[name] = getattr(op, name)
            setattr(op, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self._original.items():
            setattr(op, name, value)
        return False


def _plan_reply(*files: str, task: str = "Update docs", rationale: str = "docs only") -> str:
    lines = [f"TASK: {task}", f"RATIONALE: {rationale}", "FILES:"]
    lines += [f"- {f}" for f in files]
    return "\n".join(lines) + "\n"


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
            rc = op.run_plan(dry_run=True, guard=False)
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    assert_true(rc == 0, f"dry-run should finish cleanly, got rc={rc}")
    assert_true(PLAN.exists(), "plan file must be written in dry-run")
    out = PLAN.read_text(encoding="utf-8")
    assert_true("Allowed files:" in out and "ai_relay/README.md" in out,
                "dry-run plan content missing")
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported in dry-run")


def test_missing_packet_fails_closed() -> None:
    reset()  # no packet on disk
    calls = []
    with Patches(call_openai=lambda *a, **k: calls.append("openai") or "x"):
        code = expect_exit(lambda: op.run_plan(dry_run=True, guard=False))
    assert_true(code not in (0, "NO_EXIT"), f"missing packet must fail closed, got {code}")
    assert_true(calls == [], "no model call may happen without a packet")
    assert_true(not PLAN.exists(), "no plan may be written without a packet")


def test_empty_packet_fails_closed() -> None:
    reset()
    write_packet("   \n\n")
    code = expect_exit(lambda: op.run_plan(dry_run=True, guard=False))
    assert_true(code not in (0, "NO_EXIT"), f"empty packet must fail closed, got {code}")
    assert_true(not PLAN.exists(), "no plan may be written for an empty packet")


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
            code = expect_exit(lambda: op.run_plan(dry_run=False, guard=False))
    finally:
        if saved is not None:
            os.environ["OPENAI_API_KEY"] = saved

    assert_true(code not in (0, "NO_EXIT"), f"missing OPENAI_API_KEY must fail closed, got {code}")
    assert_true(calls == [], "no model call may happen when OPENAI_API_KEY is missing")
    assert_true(not PLAN.exists(), "no plan may be written when the key is missing")


def test_anchor_gate_accepts_real_targets() -> None:
    # a real existing file (edit target) and a new file in a real directory
    for ok in (
        "ai_relay/README.md",
        "ai_relay/openai_plan.py",
        "verify_a_brand_new_relay_thing.py",   # new file at repo root (real dir)
        "ai_relay/a_new_relay_tool.py",        # new file in ai_relay/ (real dir)
    ):
        assert_true(op._anchor_reason(ok) is None,
                    f"real/contained target should be accepted: {ok} -> {op._anchor_reason(ok)}")


def test_anchor_gate_rejects_hallucinated_targets() -> None:
    bad = [
        "ai_relay/made_up/helper.py",      # invented directory
        "totally/fake/path.md",            # invented directory tree
        "../escape.py",                    # traversal
        "a/../../escape.py",               # traversal mid-path
        "/etc/passwd",                     # absolute
        "C:/Windows/system32/x.py",        # drive letter
        "//server/share/x.py",             # UNC
        "ai_relay",                        # existing directory, not a file
        "",                                # empty
    ]
    for b in bad:
        assert_true(op._anchor_reason(b) is not None,
                    f"hallucinated/out-of-tree target must be rejected: {b!r}")
    # validate_repo_targets fails closed if any single path is bad
    code = expect_exit(lambda: op.validate_repo_targets(["ai_relay/README.md", "ai_relay/made_up/x.py"]))
    assert_true(code not in (0, "NO_EXIT"),
                f"a mix containing a hallucinated target must fail closed, got {code}")
    # an all-real set passes (returns None, no exit)
    assert_true(op.validate_repo_targets(["ai_relay/README.md"]) is None,
                "an all-real target set must pass the anchor gate")


def test_hallucinated_target_fails_closed_end_to_end() -> None:
    """A GREEN-shaped but non-existent target must refuse the whole plan."""
    reset()
    write_packet()
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    # 'verify_*.py' classifies GREEN by shape, but this dir/file does not exist.
    fake = _fake_openai_client({}, _plan_reply("ai_relay/invented_dir/verify_ghost.py"))
    try:
        code = expect_exit(lambda: op.run_plan(dry_run=False, guard=False, client=fake))
    finally:
        os.environ.pop("OPENAI_API_KEY", None)
    assert_true(code not in (0, "NO_EXIT"),
                f"a hallucinated target must fail closed end-to-end, got {code}")
    assert_true(not PLAN.exists(), "no plan may be written for a hallucinated target")


def test_real_green_plan_is_written() -> None:
    reset()
    write_packet()
    captured: dict = {}
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    fake = _fake_openai_client(
        captured,
        _plan_reply("ai_relay/README.md", task="Document the planner gate",
                    rationale="docs only, no runtime impact"),
    )
    try:
        rc = op.run_plan(dry_run=False, guard=False, client=fake)
    finally:
        os.environ.pop("OPENAI_API_KEY", None)

    assert_true(rc == 0, f"a real GREEN plan should pass, got rc={rc}")
    assert_true("anthropic" not in sys.modules, "Anthropic SDK must never be imported")
    out = PLAN.read_text(encoding="utf-8")
    assert_true("Document the planner gate" in out, "task instruction missing from plan")
    assert_true("- ai_relay/README.md" in out, "validated file missing from Allowed files")
    # the packet content reached the prompt sent to the model
    user_msg = captured["messages"][-1]["content"]
    assert_true("REVIEW PACKET" in user_msg, "the packet must be embedded in the prompt")


def test_non_green_and_overbroad_fail_closed() -> None:
    # a RED real file (config SSOT) must fail closed even though it exists
    reset()
    write_packet()
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    fake_red = _fake_openai_client({}, _plan_reply("bot_config.py"))
    try:
        code = expect_exit(lambda: op.run_plan(dry_run=False, guard=False, client=fake_red))
        assert_true(code not in (0, "NO_EXIT"), f"a RED proposal must fail closed, got {code}")
        assert_true(not PLAN.exists(), "no plan may be written for a RED proposal")

        # empty file list fails closed
        reset(); write_packet()
        fake_empty = _fake_openai_client({}, "TASK: do something\nRATIONALE: x\nFILES:\n")
        code = expect_exit(lambda: op.run_plan(dry_run=False, guard=False, client=fake_empty))
        assert_true(code not in (0, "NO_EXIT"), f"an empty file list must fail closed, got {code}")

        # over the file cap fails closed (distinct real docs, but too many to
        # survive de-dup and stay under MAX_PLAN_FILES)
        reset(); write_packet()
        many = ["README.md", "ai_relay/README.md", "PROJECT_STATUS.md",
                "docs/features.md", "docs/best_practices.md", "docs/ai_relay_overview.md",
                "BOT_WORK_QUEUE.md"]
        fake_many = _fake_openai_client({}, _plan_reply(*many))
        code = expect_exit(lambda: op.run_plan(dry_run=False, guard=False, client=fake_many))
        assert_true(code not in (0, "NO_EXIT"), f"an over-broad plan must fail closed, got {code}")
    finally:
        os.environ.pop("OPENAI_API_KEY", None)


def test_writes_only_openai_plan() -> None:
    reset()
    packet_text = "# AI Relay Review Packet\n\nstable content\n"
    write_packet(packet_text)
    before = PACKET.stat().st_mtime_ns
    with Patches(build_openai_client=lambda: (_ for _ in ()).throw(AssertionError("no client"))):
        op.run_plan(dry_run=True, guard=False)

    assert_true(PLAN.parent == TASKS, "plan must live under ai_relay/tasks/")
    assert_true(PLAN.name == "openai_plan.md", "unexpected plan filename")
    assert_true(PLAN.parent.name == "tasks" and PLAN.parent.parent.name == "ai_relay",
                "plan path is not ai_relay/tasks/openai_plan.md")
    assert_true(PACKET.stat().st_mtime_ns == before, "the input packet must not be modified")
    assert_true(PACKET.read_text(encoding="utf-8") == packet_text, "packet content changed")


def test_output_path_is_gitignored() -> None:
    rc = subprocess.run(
        ["git", "check-ignore", "-q", "ai_relay/tasks/openai_plan.md"],
        cwd=str(ROOT),
    ).returncode
    assert_true(rc == 0, "ai_relay/tasks/openai_plan.md must be gitignored")


def test_only_guard_subprocess_allowed() -> None:
    ok = [sys.executable, str(op.SAFETY_GUARD), str(PLAN)]
    assert_true(op._is_allowed(ok), "the local safety_guard.py call must be allowed")
    for bad in (["git", "push"], ["git", "commit", "-m", "x"], ["rm", "-rf", "."],
                [sys.executable, "some_other_script.py"], ["python", "safety_guard.py"]):
        assert_true(not op._is_allowed(bad), f"command should be rejected: {bad}")


def test_safety_guard_passes_clean_plan() -> None:
    reset()
    write_packet()
    rc = op.run_plan(dry_run=True, guard=True)   # canned dry-run plan is benign
    assert_true(rc == 0, f"clean plan should pass the guard, got rc={rc}")
    assert_true(not STOP_LOCK.exists(), "a benign plan must not create STOP.lock")
    reset()


def test_no_production_source_modified() -> None:
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        ROOT / "live_gates.py",
        ROOT / "bot_config.py",
        AI_RELAY / "escalation_policy.py",
        AI_RELAY / "openai_plan.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    reset()
    write_packet()
    op.run_plan(dry_run=True, guard=False)
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    # the planner source must never reach for Anthropic or a network client
    src = (AI_RELAY / "openai_plan.py").read_text(encoding="utf-8")
    for banned in ("import anthropic", "anthropic.", "ANTHROPIC_API_KEY",
                   "import requests", "import urllib"):
        assert_true(banned not in src, f"planner must not reference {banned!r}")


def main() -> None:
    tests = [
        test_dry_run_no_keys_no_network,
        test_missing_packet_fails_closed,
        test_empty_packet_fails_closed,
        test_real_mode_missing_openai_key_fails_closed,
        test_anchor_gate_accepts_real_targets,
        test_anchor_gate_rejects_hallucinated_targets,
        test_hallucinated_target_fails_closed_end_to_end,
        test_real_green_plan_is_written,
        test_non_green_and_overbroad_fail_closed,
        test_writes_only_openai_plan,
        test_output_path_is_gitignored,
        test_only_guard_subprocess_allowed,
        test_safety_guard_passes_clean_plan,
        test_no_production_source_modified,
    ]
    passed = 0
    try:
        for test in tests:
            test()
            print(f"PASS {test.__name__}")
            passed += 1
        print(f"ALL PASS ({passed}/{len(tests)})")
    finally:
        reset()


if __name__ == "__main__":
    main()
