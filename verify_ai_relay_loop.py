"""
Verifier for ai_relay/relay_loop.py.

Proves, with a mocked pipeline and NO network/keys, that the bounded relay loop
is safe and fail-closed:

  1. the default loop runs DRY-RUN once via the (mocked) pipeline and prints the
     GREEN next prompt copy-ready
  2. --real / --yes-real delegate to the pipeline as a REAL run (dry_run=False),
     preserving the confirmation guard; no real network (pipeline is mocked)
  3. --max-iterations defaults to 1; a value above the hard cap is clamped; a
     value < 1 fails closed
  4. a pipeline failure stops the loop (non-zero)
  5. a missing or empty next prompt fails closed
  6. HOLD/YELLOW and ESCALATE/RED prompts stop the loop (non-zero)
  7. relay_loop.py imports no OpenAI/Anthropic SDK, reads no API keys, and uses
     no subprocess/socket/network of its own (it delegates via a function call)
  8. running the verifier modifies no production source file

The pipeline is always mocked through relay_loop.pl.run_pipeline, so nothing here
touches the network or spends OpenAI credit.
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
import relay_loop as rl  # noqa: E402


TASKS = rl.TASKS
NEXT_PROMPT = rl.NEXT_PROMPT
pl = rl.pl


GREEN_PROMPT = (
    "# Claude Code — Next Action\n\n"
    "Relay verdict: GREEN — recommended action: PROCEED.\n\n"
    "## Instruction\nContinue with the next smallest GREEN task in the AI relay "
    "subsystem only.\n"
)
HOLD_PROMPT = (
    "Relay verdict: YELLOW — recommended action: HOLD.\n\n"
    "## Instruction\nSTOP and ask the user before doing anything else.\n"
)
ESCALATE_PROMPT = (
    "Relay verdict: RED — recommended action: ESCALATE.\n\n"
    "## Instruction\nHARD STOP. Do not continue automatically.\n"
)


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    NEXT_PROMPT.unlink(missing_ok=True)


def expect_exit(fn) -> object:
    try:
        return fn()
    except SystemExit as exc:
        return exc.code


def run(argv, **patches) -> tuple[object, str]:
    """Run rl.main(argv) capturing (exit_code_or_return, stdout)."""
    saved = {name: getattr(pl, name) for name in patches}
    for name, value in patches.items():
        setattr(pl, name, value)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            try:
                code = rl.main(argv)
            except SystemExit as exc:
                code = exc.code
    finally:
        for name, value in saved.items():
            setattr(pl, name, value)
    return code, buf.getvalue()


def _mock_pipeline(prompt_text, *, ok=True, record=None):
    """A stand-in for pl.run_pipeline: writes a synthetic prompt, returns result."""

    def fake(*, dry_run, openai_client=None, generated_at=None):
        if record is not None:
            record.append(dry_run)
        if prompt_text is None:
            NEXT_PROMPT.unlink(missing_ok=True)
        else:
            TASKS.mkdir(parents=True, exist_ok=True)
            NEXT_PROMPT.write_text(prompt_text, encoding="utf-8")
        return pl.PipelineResult(
            steps=[pl.StepResult("mock", ok, "mock")],
            effective_verdict="GREEN" if ok else None,
            recommended_action="PROCEED" if ok else None,
        )

    return fake


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_default_loop_dry_run_prints_green() -> None:
    reset()
    rec: list[bool] = []
    code, out = run([], run_pipeline=_mock_pipeline(GREEN_PROMPT, record=rec))
    assert_true(code == 0, f"default loop should succeed, got {code}")
    assert_true(rec == [True], f"default must run DRY-RUN (dry_run=True) exactly once, got {rec}")
    assert_true("DRY-RUN" in out and "REAL" not in out.replace("DRY-RUN", ""),
                "default banner must say DRY-RUN only")
    assert_true("COPY-READY CLAUDE CODE PROMPT" in out, "must print a copy-ready prompt")
    assert_true("next smallest GREEN task" in out, "the GREEN prompt body must be printed")
    reset()


def test_real_and_yes_real_delegate_as_real() -> None:
    reset()
    # --yes-real: explicit confirmation, no prompt; pipeline mocked (no network)
    rec: list[bool] = []
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    try:
        code, out = run(["--yes-real"], run_pipeline=_mock_pipeline(GREEN_PROMPT, record=rec))
    finally:
        os.environ.pop("OPENAI_API_KEY", None)
    assert_true(code == 0, f"--yes-real loop should succeed, got {code}")
    # dry_run must be False for a real run
    assert_true(rec and all(r is False for r in rec), f"--yes-real must delegate dry_run=False, got {rec}")
    assert_true("REAL" in out and "BILLED" in out, "--yes-real must announce a billed REAL run")
    assert_true("anthropic" not in sys.modules and "openai" not in sys.modules,
                "no model SDK may be imported (pipeline mocked)")

    # --real with interactive REAL confirmation, delegated to the pipeline guard
    reset()
    rec2: list[bool] = []
    saved_tty, saved_prompt = pl._stdin_is_interactive, pl._prompt_confirmation
    pl._stdin_is_interactive = lambda: True
    pl._prompt_confirmation = lambda: "REAL"
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    try:
        code, out = run(["--real"], run_pipeline=_mock_pipeline(GREEN_PROMPT, record=rec2))
    finally:
        pl._stdin_is_interactive, pl._prompt_confirmation = saved_tty, saved_prompt
        os.environ.pop("OPENAI_API_KEY", None)
    assert_true(code == 0, f"--real with REAL confirmation should succeed, got {code}")
    assert_true(rec2 and all(r is False for r in rec2), "--real must delegate dry_run=False")
    reset()


def test_real_without_confirmation_fails_closed() -> None:
    reset()
    rec: list[bool] = []
    saved_tty = pl._stdin_is_interactive
    pl._stdin_is_interactive = lambda: False  # non-interactive -> guard fails closed
    os.environ["OPENAI_API_KEY"] = "dummy-openai"
    try:
        code, out = run(["--real"], run_pipeline=_mock_pipeline(GREEN_PROMPT, record=rec))
    finally:
        pl._stdin_is_interactive = saved_tty
        os.environ.pop("OPENAI_API_KEY", None)
    assert_true(code not in (0, None), f"--real without confirmation must fail closed, got {code}")
    assert_true(rec == [], "the pipeline must not run without REAL confirmation")
    reset()


def test_max_iterations_default_one() -> None:
    reset()
    rec: list[bool] = []
    code, out = run([], run_pipeline=_mock_pipeline(GREEN_PROMPT, record=rec))
    assert_true(code == 0 and len(rec) == 1, f"default must be exactly 1 iteration, got {rec}")
    reset()


def test_max_iterations_clamped_to_cap() -> None:
    reset()
    rec: list[bool] = []
    code, out = run(["--max-iterations", "10"], run_pipeline=_mock_pipeline(GREEN_PROMPT, record=rec))
    assert_true(code == 0, f"clamped loop should still succeed, got {code}")
    assert_true(len(rec) == rl.MAX_ITER_CAP, f"iterations must clamp to cap {rl.MAX_ITER_CAP}, got {len(rec)}")
    assert_true("clamping" in out.lower(), "a clamp notice must be printed")
    reset()


def test_max_iterations_below_one_fails_closed() -> None:
    reset()
    rec: list[bool] = []
    code, out = run(["--max-iterations", "0"], run_pipeline=_mock_pipeline(GREEN_PROMPT, record=rec))
    assert_true(code not in (0, None), f"--max-iterations 0 must fail closed, got {code}")
    assert_true(rec == [], "no pipeline run may happen with an invalid iteration count")
    reset()


def test_pipeline_failure_stops_loop() -> None:
    reset()
    rec: list[bool] = []
    code, out = run(["--max-iterations", "3"],
                    run_pipeline=_mock_pipeline(GREEN_PROMPT, ok=False, record=rec))
    assert_true(code not in (0, None), f"pipeline failure must stop the loop, got {code}")
    assert_true(len(rec) == 1, f"loop must stop after the first failing run, got {len(rec)}")
    assert_true("FAIL-CLOSED" in out, "a fail-closed message must be printed")
    reset()


def test_missing_next_prompt_fails_closed() -> None:
    reset()
    code, out = run([], run_pipeline=_mock_pipeline(None))  # ok run but writes no prompt
    assert_true(code not in (0, None), f"missing next prompt must fail closed, got {code}")
    assert_true("missing" in out.lower(), "missing-prompt reason must be reported")
    reset()


def test_empty_next_prompt_fails_closed() -> None:
    reset()
    code, out = run([], run_pipeline=_mock_pipeline("   \n\n"))
    assert_true(code not in (0, None), f"empty next prompt must fail closed, got {code}")
    assert_true("empty" in out.lower(), "empty-prompt reason must be reported")
    reset()


def test_hold_prompt_stops_loop() -> None:
    reset()
    rec: list[bool] = []
    code, out = run(["--max-iterations", "3"], run_pipeline=_mock_pipeline(HOLD_PROMPT, record=rec))
    assert_true(code not in (0, None), f"HOLD prompt must stop the loop, got {code}")
    assert_true(len(rec) == 1, "loop must stop after the first non-GREEN prompt")
    assert_true("GREEN/PROCEED continue-prompt" in out, "stop reason must be reported")
    reset()


def test_escalate_prompt_stops_loop() -> None:
    reset()
    rec: list[bool] = []
    code, out = run(["--max-iterations", "3"], run_pipeline=_mock_pipeline(ESCALATE_PROMPT, record=rec))
    assert_true(code not in (0, None), f"ESCALATE prompt must stop the loop, got {code}")
    assert_true(len(rec) == 1, "loop must stop on a hard-stop prompt")
    reset()


def test_green_prompt_printed_copy_ready() -> None:
    assert_true(rl.is_continue_prompt(GREEN_PROMPT), "GREEN/PROCEED must be a continue-prompt")
    assert_true(not rl.is_continue_prompt(HOLD_PROMPT), "HOLD must not be a continue-prompt")
    assert_true(not rl.is_continue_prompt(ESCALATE_PROMPT), "ESCALATE must not be a continue-prompt")
    assert_true(not rl.is_continue_prompt("no verdict here"), "ambiguous text must fail closed")


def test_source_no_model_or_network_and_no_keys() -> None:
    reset()
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    try:
        code, _ = run([], run_pipeline=_mock_pipeline(GREEN_PROMPT))
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    assert_true(code == 0, "loop must run with no API keys present")
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the loop")
    src = (AI_RELAY / "relay_loop.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "OPENAI_API_KEY",
                   "ANTHROPIC_API_KEY", "import requests", "import urllib",
                   "import http.client", "socket.", "import subprocess", "subprocess."):
        assert_true(banned not in src, f"relay_loop.py must not reference {banned!r}")
    reset()


def test_no_production_source_modified() -> None:
    reset()
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "relay_pipeline.py",
        AI_RELAY / "relay_loop.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    run([], run_pipeline=_mock_pipeline(GREEN_PROMPT))
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")
    reset()


def main() -> None:
    tests = [
        test_default_loop_dry_run_prints_green,
        test_real_and_yes_real_delegate_as_real,
        test_real_without_confirmation_fails_closed,
        test_max_iterations_default_one,
        test_max_iterations_clamped_to_cap,
        test_max_iterations_below_one_fails_closed,
        test_pipeline_failure_stops_loop,
        test_missing_next_prompt_fails_closed,
        test_empty_next_prompt_fails_closed,
        test_hold_prompt_stops_loop,
        test_escalate_prompt_stops_loop,
        test_green_prompt_printed_copy_ready,
        test_source_no_model_or_network_and_no_keys,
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
