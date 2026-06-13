"""
Verifier for ai_relay/autonomous_runner.py.

Proves, with a fully mocked subprocess layer (no real Claude / OpenAI / network),
that the bounded autonomous runner is safe and fail-closed:

  1. a missing Claude CLI fails closed
  2. an unsupported (no non-interactive flag) Claude --help fails closed
  3. the default run uses DRY-RUN review (never passes the pipeline --yes-real)
  4. --real-review maps to the pipeline's explicit --yes-real override
  5. iterations are bounded: default 1, clamped to the hard cap, < 1 fails closed
  6. a GREEN/PROCEED verdict proceeds within the cap
  7. a YELLOW/HOLD verdict stops and asks
  8. a RED/ESCALATE verdict and a present STOP.lock both hard-stop
  9. a failed verifier stops the run
 10. an unexpected dirty git status stops the run before Claude is fed
 11. no Anthropic / API-key handling exists; no OpenAI/Anthropic import
 12. the runner can never push (allowlist rejects git push/commit/add)
 13. running the verifier modifies no production source file

The Claude command and every other subprocess are mocked through
autonomous_runner._raw_run, so nothing here spawns Claude, calls OpenAI, or hits
the network. The verifier list is mocked small for speed.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import autonomous_runner as ar  # noqa: E402


TASKS = ar.TASKS
NEXT_PROMPT = ar.NEXT_PROMPT
STOP_LOCK = ar.STOP_LOCK


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


GREEN_PROMPT = (
    "# Claude Code — Next Action\n\nRelay verdict: GREEN — recommended action: PROCEED.\n"
    "## Instruction\nContinue with the next smallest GREEN task only.\n"
)
YELLOW_PROMPT = (
    "Relay verdict: YELLOW — recommended action: HOLD.\n## Instruction\nSTOP and ask the user.\n"
)
RED_PROMPT = (
    "Relay verdict: RED — recommended action: ESCALATE.\n## Instruction\nHARD STOP.\n"
)

# small mocked verifier list (keeps the loop fast; real discovery is patched out)
_FAKE_VERIFIERS = [Path("verify_a.py"), Path("verify_b.py")]


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    NEXT_PROMPT.unlink(missing_ok=True)


def write_prompt(text: str) -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    NEXT_PROMPT.write_text(text, encoding="utf-8")


def _cp(cmd, rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)


def make_raw_run(*, help_text="usage\n  --print  Print mode", help_rc=0,
                 claude_missing=False, claude_rc=0, verifier_rc=0, fail_verifier=None,
                 analysis_rc=0, pipeline_rc=0, shownext_rc=0, git_status="",
                 record=None):
    """Build a _raw_run replacement covering every allowlisted command."""

    def fake(cmd, **kwargs):
        if record is not None:
            record.append(list(cmd))
        c0 = cmd[0]
        if c0 == ar.CLAUDE_BIN:
            if claude_missing:
                raise FileNotFoundError(c0)
            if cmd[1:] == ["--help"]:
                return _cp(cmd, help_rc, stdout=help_text)
            return _cp(cmd, claude_rc, stdout="claude done")
        if c0 == "git":
            if cmd[1] == "status":
                return _cp(cmd, 0, stdout=git_status)
            return _cp(cmd, 0, stdout="")
        if ar._is_python(c0):
            base = os.path.basename(cmd[1]) if len(cmd) > 1 else ""
            if base.startswith("verify_"):
                rc = 1 if (fail_verifier and base == fail_verifier) else verifier_rc
                return _cp(cmd, rc, stdout="")
            if base == "run_analysis.py":
                return _cp(cmd, analysis_rc, stdout="done")
            if base == "relay_pipeline.py":
                return _cp(cmd, pipeline_rc, stdout="pipeline")
            if base == "relay_operator.py":
                return _cp(cmd, shownext_rc, stdout="next")
        return _cp(cmd, 0, stdout="")

    return fake


class Patches:
    def __init__(self, **overrides):
        self._overrides = overrides
        self._original: dict = {}

    def __enter__(self):
        for name, value in self._overrides.items():
            self._original[name] = getattr(ar, name)
            setattr(ar, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self._original.items():
            setattr(ar, name, value)
        return False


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


def run_main(argv, raw_run, *, with_stop_lock=False):
    """Run ar.main(argv) with a mocked subprocess layer; return (code, stdout)."""
    buf = io.StringIO()
    with Patches(_raw_run=raw_run, discover_verifiers=lambda: list(_FAKE_VERIFIERS)):
        with stop_lock_state(with_stop_lock):
            try:
                with contextlib.redirect_stdout(buf):
                    code = ar.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
    return code, buf.getvalue()


def _claude_cmds(record):
    return [c for c in record if c and c[0] == ar.CLAUDE_BIN and c[1:] != ["--help"]]


def _pipeline_cmds(record):
    return [c for c in record if ar._is_python(c[0]) and len(c) > 1
            and os.path.basename(c[1]) == "relay_pipeline.py"]


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_missing_claude_cli_fails_closed() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(claude_missing=True, record=rec))
    assert_true(code not in (0, None), f"missing Claude CLI must fail closed, got {code}")
    assert_true("FAIL-CLOSED" in out, "a fail-closed message must be printed")
    assert_true(_claude_cmds(rec) == [], "no Claude run may happen when the CLI is missing")
    reset()


def test_unsupported_noninteractive_fails_closed() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(help_text="usage: claude [options]\n  --version",
                                          record=rec))
    assert_true(code not in (0, None), f"unsupported non-interactive mode must fail closed, got {code}")
    assert_true("no supported non-interactive" in out.lower(), "must report the missing capability")
    assert_true(_claude_cmds(rec) == [], "no Claude run without a supported mode")
    reset()


def test_default_run_is_dry_run_no_real() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(record=rec))
    assert_true(code == 0, f"default GREEN run should succeed, got {code}")
    pls = _pipeline_cmds(rec)
    assert_true(pls, "the relay pipeline must be invoked")
    assert_true(all("--yes-real" not in c for c in pls),
                "default run must NOT pass --yes-real (no real OpenAI spend)")
    assert_true(len(_claude_cmds(rec)) == 1, "default must run exactly 1 iteration")
    assert_true("DRY-RUN" in out, "banner must say DRY-RUN")
    reset()


def test_real_review_maps_to_yes_real() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main(["--real-review"], make_raw_run(record=rec))
    assert_true(code == 0, f"--real-review GREEN run should succeed, got {code}")
    pls = _pipeline_cmds(rec)
    assert_true(pls and all("--yes-real" in c for c in pls),
                "--real-review must invoke the pipeline with --yes-real")
    assert_true("REAL" in out, "banner must indicate a REAL billed review")
    reset()


def test_iterations_default_one_and_cap() -> None:
    # default 1
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, _ = run_main([], make_raw_run(record=rec))
    assert_true(code == 0 and len(_claude_cmds(rec)) == 1, "default must be exactly 1 iteration")

    # clamp above cap
    reset(); write_prompt(GREEN_PROMPT)
    rec2: list = []
    code, out = run_main(["--max-iterations", "9"], make_raw_run(record=rec2))
    assert_true(code == 0, f"clamped run should succeed, got {code}")
    assert_true(len(_claude_cmds(rec2)) == ar.MAX_ITER_CAP,
                f"iterations must clamp to {ar.MAX_ITER_CAP}, got {len(_claude_cmds(rec2))}")
    assert_true("clamping" in out.lower(), "a clamp notice must be printed")

    # < 1 fails closed
    reset(); write_prompt(GREEN_PROMPT)
    rec3: list = []
    code, _ = run_main(["--max-iterations", "0"], make_raw_run(record=rec3))
    assert_true(code not in (0, None), "--max-iterations 0 must fail closed")
    assert_true(_claude_cmds(rec3) == [], "no Claude run with an invalid iteration count")
    reset()


def test_green_loop_proceeds_within_cap() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main(["--max-iterations", "2"], make_raw_run(record=rec))
    assert_true(code == 0, f"GREEN loop should complete, got {code}")
    assert_true(len(_claude_cmds(rec)) == 2, "GREEN must proceed for the full requested count")
    assert_true("all GREEN/PROCEED" in out, "completion message expected")
    reset()


def test_yellow_stops_and_asks() -> None:
    reset(); write_prompt(YELLOW_PROMPT)
    rec: list = []
    code, out = run_main(["--max-iterations", "3"], make_raw_run(record=rec))
    assert_true(code not in (0, None), f"YELLOW must stop, got {code}")
    assert_true(len(_claude_cmds(rec)) == 1, "YELLOW must stop after the first iteration")
    assert_true("ASK" in out.upper(), "YELLOW must ask the operator")
    reset()


def test_red_hard_stops() -> None:
    reset(); write_prompt(RED_PROMPT)
    rec: list = []
    code, out = run_main(["--max-iterations", "3"], make_raw_run(record=rec))
    assert_true(code not in (0, None), f"RED must hard stop, got {code}")
    assert_true(len(_claude_cmds(rec)) == 1, "RED must stop after the first iteration")
    assert_true("HARD STOP" in out, "RED must announce a hard stop")
    reset()


def test_stop_lock_hard_stops() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    # STOP.lock present from the start -> pre-iteration guard fails closed
    code, out = run_main([], make_raw_run(record=rec), with_stop_lock=True)
    assert_true(code not in (0, None), f"STOP.lock must hard stop, got {code}")
    assert_true(_claude_cmds(rec) == [], "no Claude run while STOP.lock exists")
    reset()


def test_verifier_failure_stops() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(fail_verifier="verify_b.py", record=rec))
    assert_true(code not in (0, None), f"a failed verifier must stop the run, got {code}")
    assert_true("verifier failed" in out.lower(), "the failing verifier must be reported")
    reset()


def test_unexpected_dirty_git_stops() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(git_status=" M strategy_config.json\n", record=rec))
    assert_true(code not in (0, None), f"dirty git must stop, got {code}")
    assert_true(_claude_cmds(rec) == [], "Claude must not be fed when the tree is unexpectedly dirty")
    assert_true("dirty git" in out.lower(), "the dirty status must be reported")
    reset()


def test_no_anthropic_or_keys_and_no_push() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    try:
        code, _ = run_main([], make_raw_run())
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    assert_true(code == 0, "runner must work with no API keys present")
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the runner")
    src = (AI_RELAY / "autonomous_runner.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        assert_true(banned not in src, f"runner must not reference {banned!r}")
    # the runner can never push or otherwise mutate git
    for bad in (["git", "push"], ["git", "commit", "-m", "x"], ["git", "add", "."],
                ["git", "push", "origin", "main"]):
        assert_true(not ar._is_allowed(bad), f"allowlist must reject mutating git: {bad}")
    reset()


def test_allowlist_rejects_arbitrary_and_unknown() -> None:
    for bad in (["rm", "-rf", "."], ["curl", "http://x"], ["bash", "-c", "x"],
                [sys.executable, "evil.py"], [sys.executable, str(ar.PIPELINE), "--real"],
                [sys.executable, str(ar.OPERATOR), "status"]):
        assert_true(not ar._is_allowed(bad), f"allowlist must reject: {bad}")
    for good in ([ar.CLAUDE_BIN, "--help"], [ar.CLAUDE_BIN, "--print", "hi"],
                 ["git", "status", "--short"], [sys.executable, "run_analysis.py"],
                 [sys.executable, "verify_x.py"],
                 [sys.executable, str(ar.PIPELINE), "--yes-real"],
                 [sys.executable, str(ar.OPERATOR), "show-next"]):
        assert_true(ar._is_allowed(good), f"allowlist must permit: {good}")


def test_missing_next_prompt_fails_closed() -> None:
    reset()  # no prompt on disk
    rec: list = []
    code, out = run_main([], make_raw_run(record=rec))
    assert_true(code not in (0, None), f"missing next prompt must fail closed, got {code}")
    assert_true("missing" in out.lower(), "missing-prompt reason must be reported")
    assert_true(_claude_cmds(rec) == [], "Claude must not be fed without a next prompt")
    reset()


def test_no_production_source_modified() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "relay_pipeline.py",
        AI_RELAY / "autonomous_runner.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    run_main([], make_raw_run())
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def main() -> None:
    tests = [
        test_missing_claude_cli_fails_closed,
        test_unsupported_noninteractive_fails_closed,
        test_default_run_is_dry_run_no_real,
        test_real_review_maps_to_yes_real,
        test_iterations_default_one_and_cap,
        test_green_loop_proceeds_within_cap,
        test_yellow_stops_and_asks,
        test_red_hard_stops,
        test_stop_lock_hard_stops,
        test_verifier_failure_stops,
        test_unexpected_dirty_git_stops,
        test_no_anthropic_or_keys_and_no_push,
        test_allowlist_rejects_arbitrary_and_unknown,
        test_missing_next_prompt_fails_closed,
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
