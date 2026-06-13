"""
Verifier for ai_relay/relay_operator.py.

Proves, with NO network and NO API keys, that the operator helper is a safe,
read-only inspector:

  1. `status` reports STOP.lock present vs. absent correctly
  2. `status` reports task-file presence and prints relay_pipeline_status.md
  3. `show-next` / `show-review` / `show-packet` print their file
  4. each `show-*` fails closed (rc != 0) when its file is missing
  5. no API keys are read; no OpenAI/Anthropic import; no subprocess/socket/network
  6. the operator writes/creates/deletes NO files (mtimes + dir listing unchanged,
     and it never removes STOP.lock)
  7. running the verifier modifies no production source file

The helper is pure read-only string work against synthetic task files; there is
nothing to mock. STOP.lock state is snapshotted and restored so a real safety
stop is never clobbered.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import relay_operator as op  # noqa: E402


TASKS = op.TASKS
STOP_LOCK = op.STOP_LOCK


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


_SYNTH = {
    op.PACKET: "# AI Relay Review Packet\n\n(synthetic packet)\n",
    op.REVIEW: "1. Classification: GREEN\n3. Local commit safe: yes\n",
    op.NEXT_PROMPT: "# Claude Code — Next Action\n\nContinue the next smallest GREEN task.\n",
    op.PIPELINE_STATUS: "# AI Relay — Pipeline Status\n\n**Overall: OK**\n",
    op.ACTION_SUMMARY: "# AI Relay — Local Action Summary\n\n**Effective verdict: GREEN**\n",
    op.RELEASE_REPORT: "# AI Relay — Release Report\n\n**Push-ready: UNKNOWN**\n",
}


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    for path in (op.PACKET, op.REVIEW, op.ACTION_SUMMARY, op.PIPELINE_STATUS,
                 op.NEXT_PROMPT, op.VERIFIER_SUMMARY, op.RELEASE_REPORT):
        path.unlink(missing_ok=True)


def write_synth() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    for path, text in _SYNTH.items():
        path.write_text(text, encoding="utf-8")


def run(argv: list[str]) -> tuple[int, str]:
    """Run main(argv), capturing (exit_code, stdout)."""
    buf = io.StringIO()
    code: int
    try:
        with contextlib.redirect_stdout(buf):
            code = op.main(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    return code, buf.getvalue()


@contextlib.contextmanager
def stop_lock_state(present: bool):
    """Set STOP.lock present/absent for the test, then restore the original."""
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


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_status_reports_stop_lock_absent() -> None:
    reset()
    write_synth()
    with stop_lock_state(False):
        code, out = run(["status"])
    assert_true(code == 0, f"status should exit 0, got {code}")
    assert_true("STOP.lock: absent" in out, "status must report STOP.lock absent")
    reset()


def test_status_reports_stop_lock_present() -> None:
    reset()
    write_synth()
    with stop_lock_state(True):
        code, out = run(["status"])
        # operator must NOT delete STOP.lock
        assert_true(STOP_LOCK.exists(), "operator must not remove STOP.lock")
    assert_true(code == 0, f"status should exit 0, got {code}")
    assert_true("STOP.lock: PRESENT" in out, "status must report STOP.lock present")
    reset()


def test_status_reports_files_and_pipeline_status() -> None:
    reset()
    write_synth()
    with stop_lock_state(False):
        code, out = run(["status"])
    assert_true("[present] review_packet.md" in out, "status must show present task files")
    assert_true("[missing] verifier_summary.md" in out, "status must show missing task files")
    assert_true("Overall: OK" in out, "status must print the pipeline status content")
    reset()


def test_show_commands_print_files() -> None:
    reset()
    write_synth()
    for argv, needle in (
        (["show-next"], "next smallest GREEN task"),
        (["show-review"], "Classification: GREEN"),
        (["show-packet"], "synthetic packet"),
        (["show-action"], "Effective verdict: GREEN"),
        (["show-pipeline"], "Overall: OK"),
        (["show-release"], "Push-ready: UNKNOWN"),
    ):
        code, out = run(argv)
        assert_true(code == 0, f"{argv} should exit 0, got {code}")
        assert_true(needle in out, f"{argv} must print its file (missing {needle!r})")
    reset()


def test_show_commands_fail_closed_when_missing() -> None:
    reset()  # no task files present
    for argv in (["show-next"], ["show-review"], ["show-packet"],
                 ["show-action"], ["show-pipeline"], ["show-release"]):
        code, out = run(argv)
        assert_true(code not in (0, None), f"{argv} must fail closed when file missing, got {code}")
        assert_true("FAIL-CLOSED" in out, f"{argv} must print a fail-closed message")
    reset()


def test_no_api_keys_no_model_no_network_imports() -> None:
    reset()
    write_synth()
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    try:
        with stop_lock_state(False):
            code, _ = run(["status"])
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    assert_true(code == 0, "operator must run with no API keys present")
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the operator")
    src = (AI_RELAY / "relay_operator.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "OPENAI_API_KEY",
                   "ANTHROPIC_API_KEY", "import requests", "import urllib",
                   "import http.client", "socket.", "import subprocess",
                   "subprocess.", "os.remove", "unlink", "write_text", "open("):
        assert_true(banned not in src, f"operator must not reference {banned!r}")
    reset()


def test_operator_writes_no_files() -> None:
    reset()
    write_synth()
    before = sorted(p.name for p in TASKS.iterdir())
    mtimes = {p: p.stat().st_mtime_ns for p in TASKS.iterdir()}
    with stop_lock_state(False):
        run(["status"])
        run(["show-next"])
        run(["show-review"])
        run(["show-packet"])
        run(["show-action"])
        run(["show-pipeline"])
        run(["show-release"])  # all files exist; missing-file path tested elsewhere
    after = sorted(p.name for p in TASKS.iterdir())
    assert_true(before == after, f"operator changed the tasks dir listing: {before} -> {after}")
    for p, mt in mtimes.items():
        assert_true(p.stat().st_mtime_ns == mt, f"operator modified a file: {p}")
    reset()


def test_missing_file_is_not_created() -> None:
    reset()  # ensure absent
    assert_true(not op.NEXT_PROMPT.exists(), "precondition: next prompt absent")
    run(["show-next"])  # fails closed
    assert_true(not op.NEXT_PROMPT.exists(), "a failed show-* must not create the file")
    reset()


def test_readme_documents_new_show_commands() -> None:
    readme = (AI_RELAY / "README.md").read_text(encoding="utf-8")
    for cmd in ("show-action", "show-pipeline", "show-release"):
        assert_true(cmd in readme, f"README must document the {cmd} operator command")


def test_no_production_source_modified() -> None:
    reset()
    write_synth()
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "relay_pipeline.py",
        AI_RELAY / "relay_operator.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    with stop_lock_state(False):
        run(["status"])
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def main() -> None:
    tests = [
        test_status_reports_stop_lock_absent,
        test_status_reports_stop_lock_present,
        test_status_reports_files_and_pipeline_status,
        test_show_commands_print_files,
        test_show_commands_fail_closed_when_missing,
        test_no_api_keys_no_model_no_network_imports,
        test_operator_writes_no_files,
        test_missing_file_is_not_created,
        test_readme_documents_new_show_commands,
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
