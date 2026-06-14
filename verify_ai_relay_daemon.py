"""
Verifier for ai_relay/relay_daemon.py.

Proves, with a mocked runner and NO network/keys/Claude, that the bounded daemon
supervisor is safe and fail-closed:

  1. the default daemon runs DRY-RUN: it never passes --real-review to the runner
  2. --real-review is passed straight through to the runner (the only billed path)
  3. it runs multiple cycles up to --max-cycles, sleeping the interval between them
  4. --max-cycles defaults sanely; a value above the hard cap is clamped; < 1
     fails closed (no cycle runs)
  5. a non-zero runner result (YELLOW/RED/no-op/fail-closed) stops the daemon
     immediately and propagates the code; a runner SystemExit is treated the same
  6. a STOP.lock present before a cycle fails closed without running the runner
  7. the wall-clock --max-runtime budget stops the daemon cleanly before a new
     cycle; --max-runtime < 0 fails closed
  8. the per-cycle argv carries iterations/permission-mode/claude-cmd through to
     the runner unchanged
  9. relay_daemon.py imports no OpenAI/Anthropic SDK, reads no API keys, and runs
     no subprocess/socket/network of its own (any git push is delegated to the
     allowlisted auto_push module, never performed in the daemon's own source)
 10. unattended push is OFF by default; --auto-push requires the explicit
     --yes-push confirmation (else fail-closed); when enabled it invokes the
     auto-pusher after each GREEN cycle, re-checks STOP.lock before the push, and
     stops fail-closed (propagating the code) if a push is refused/fails
 11. running the verifier modifies no production source file

The runner AND the pusher are always mocked, so nothing here touches the network,
runs Claude, runs git, or spends OpenAI credit.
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
import relay_daemon as rd  # noqa: E402


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


class FakeRunner:
    """A stand-in for autonomous_runner.main.

    Records each cycle's argv and returns codes from a supplied sequence (the last
    code repeats if more cycles run than codes given). A code may be an int (the
    runner's return) or an Exception instance to raise (its SystemExit path).
    """

    def __init__(self, codes):
        self.codes = list(codes)
        self.calls: list[list] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        idx = min(len(self.calls) - 1, len(self.codes) - 1)
        code = self.codes[idx]
        if isinstance(code, BaseException):
            raise code
        return code


class FakePusher:
    """A stand-in for auto_push.push_green.

    Records each push call's kwargs and returns codes from a supplied sequence
    (the last repeats). A code may be an int or an Exception to raise.
    """

    def __init__(self, codes=(0,)):
        self.codes = list(codes)
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(dict(kwargs))
        idx = min(len(self.calls) - 1, len(self.codes) - 1)
        code = self.codes[idx]
        if isinstance(code, BaseException):
            raise code
        return code


class FakeClock:
    """Monotonic clock that advances a fixed step on every read."""

    def __init__(self, step=0.0, start=0.0):
        self.t = start
        self.step = step

    def __call__(self):
        now = self.t
        self.t += self.step
        return now


def run_daemon(**kwargs):
    """Call rd.run_daemon capturing (exit_code_or_return, stdout)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            code = rd.run_daemon(**kwargs)
        except SystemExit as exc:
            code = exc.code
    return code, buf.getvalue()


_SILENT_SLEEP = lambda _s: None  # noqa: E731


def _base_kwargs(runner, **over):
    kw = dict(
        runner=runner,
        pusher=FakePusher([0]),        # never the real git pusher; push is off unless a test opts in
        sleep=_SILENT_SLEEP,
        clock=FakeClock(step=0.0),     # time never advances -> runtime budget never trips
        is_stopped=lambda: False,
        interval=0,                    # no real waiting in tests
        max_runtime=0,                 # disable wall-clock budget unless a test sets it
    )
    kw.update(over)
    return kw


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_default_is_dry_run() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=1))
    assert_true(code == 0, f"default daemon should succeed, got {code}")
    assert_true(len(runner.calls) == 1, f"expected 1 cycle, got {len(runner.calls)}")
    assert_true("--real-review" not in runner.calls[0],
                "default daemon must NOT pass --real-review (dry-run)")
    assert_true("DRY-RUN" in out, "banner must say DRY-RUN")


def test_real_review_passed_through() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=1, real_review=True))
    assert_true(code == 0, f"real-review daemon should run, got {code}")
    assert_true("--real-review" in runner.calls[0],
                "--real-review must be passed through to the runner")
    assert_true("REAL (billed)" in out, "banner must announce a billed run")


def test_runs_multiple_cycles_and_sleeps() -> None:
    runner = FakeRunner([0, 0, 0])
    sleeps: list[float] = []
    kw = _base_kwargs(runner, max_cycles=3, interval=120)
    kw["sleep"] = lambda s: sleeps.append(s)
    code, out = run_daemon(**kw)
    assert_true(code == 0, f"all-GREEN multi-cycle should succeed, got {code}")
    assert_true(len(runner.calls) == 3, f"expected 3 cycles, got {len(runner.calls)}")
    # sleeps only BETWEEN cycles (not after the last)
    assert_true(sleeps == [120, 120], f"expected sleeps between cycles only, got {sleeps}")


def test_max_cycles_clamped_to_cap() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=10_000))
    assert_true(code == 0, f"clamped daemon should still succeed, got {code}")
    assert_true(len(runner.calls) == rd.MAX_CYCLES_CAP,
                f"cycles must clamp to cap {rd.MAX_CYCLES_CAP}, got {len(runner.calls)}")
    assert_true("clamping" in out.lower(), "a clamp notice must be printed")


def test_max_cycles_below_one_fails_closed() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=0))
    assert_true(code not in (0, None), f"--max-cycles 0 must fail closed, got {code}")
    assert_true(runner.calls == [], "no cycle may run with an invalid cycle count")


def test_nonzero_runner_result_stops_and_propagates() -> None:
    # YELLOW/RED/no-op all surface as a non-zero return from the runner.
    runner = FakeRunner([0, 2, 0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=3))
    assert_true(code == 2, f"daemon must propagate the runner's non-zero code, got {code}")
    assert_true(len(runner.calls) == 2, f"daemon must stop after the failing cycle, got {len(runner.calls)}")
    assert_true("STOPS fail-closed" in out, "a fail-closed stop must be reported")


def test_runner_systemexit_treated_as_failure() -> None:
    runner = FakeRunner([SystemExit(2)])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=3))
    assert_true(code == 2, f"a runner SystemExit must stop the daemon with its code, got {code}")
    assert_true(len(runner.calls) == 1, "daemon must stop after the SystemExit cycle")


def test_stop_lock_before_cycle_fails_closed() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=3, is_stopped=lambda: True))
    assert_true(code not in (0, None), f"STOP.lock must fail closed, got {code}")
    assert_true(runner.calls == [], "no cycle may run while STOP.lock exists")
    assert_true("STOP.lock" in out, "STOP.lock reason must be reported")


def test_runtime_budget_stops_before_new_cycle() -> None:
    # Clock advances 100s per read; with a 150s budget only the first cycle runs.
    runner = FakeRunner([0, 0, 0])
    kw = _base_kwargs(runner, max_cycles=3, max_runtime=150)
    kw["clock"] = FakeClock(step=100.0)
    code, out = run_daemon(**kw)
    assert_true(code == 0, f"runtime-budget stop should be a clean stop, got {code}")
    assert_true(len(runner.calls) == 1,
                f"only cycles within the runtime budget may run, got {len(runner.calls)}")
    assert_true("budget" in out.lower(), "a runtime-budget notice must be printed")


def test_negative_runtime_fails_closed() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=1, max_runtime=-1))
    assert_true(code not in (0, None), f"--max-runtime < 0 must fail closed, got {code}")
    assert_true(runner.calls == [], "no cycle may run with an invalid runtime budget")


def test_negative_interval_fails_closed() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=1, interval=-5))
    assert_true(code not in (0, None), f"--interval < 0 must fail closed, got {code}")
    assert_true(runner.calls == [], "no cycle may run with an invalid interval")


def test_argv_carries_runner_flags() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(
        runner, max_cycles=1, iterations_per_cycle=2,
        permission_mode="plan", claude_cmd="claude.cmd", allow_api_env=True,
    ))
    assert_true(code == 0, f"daemon should run, got {code}")
    argv = runner.calls[0]
    assert_true(argv[:2] == ["--max-iterations", "2"], f"iterations must lead argv, got {argv}")
    assert_true("--claude-permission-mode" in argv and "plan" in argv,
                f"permission mode must pass through, got {argv}")
    assert_true("--claude-cmd" in argv and "claude.cmd" in argv,
                f"claude-cmd must pass through, got {argv}")
    assert_true("--allow-claude-api-env" in argv, f"api-env flag must pass through, got {argv}")


def test_build_runner_argv_default_is_minimal_and_unbilled() -> None:
    argv = rd.build_runner_argv(
        real_review=False, iterations_per_cycle=1,
        permission_mode=rd.ar.DEFAULT_PERMISSION_MODE, claude_cmd=None, allow_api_env=False,
    )
    assert_true("--real-review" not in argv, "default argv must not be billed")
    assert_true("--allow-claude-api-env" not in argv, "default argv must strip API auth")
    assert_true(argv[:2] == ["--max-iterations", "1"], f"unexpected default argv: {argv}")


def test_push_disabled_by_default() -> None:
    runner = FakeRunner([0])
    pusher = FakePusher([0])
    code, out = run_daemon(**_base_kwargs(runner, pusher=pusher, max_cycles=1))
    assert_true(code == 0, f"default daemon should succeed, got {code}")
    assert_true(pusher.calls == [], "default daemon must NOT push (no pusher call)")
    assert_true("push: DISABLED" in out, "banner must announce push DISABLED")


def test_auto_push_requires_yes_push() -> None:
    runner = FakeRunner([0])
    pusher = FakePusher([0])
    code, out = run_daemon(**_base_kwargs(
        runner, pusher=pusher, max_cycles=1, auto_push=True, yes_push=False))
    assert_true(code not in (0, None), f"--auto-push without --yes-push must fail closed, got {code}")
    assert_true(runner.calls == [], "no cycle may run when push enablement fails closed")
    assert_true(pusher.calls == [], "no push may run when push enablement fails closed")


def test_auto_push_pushes_each_green_cycle() -> None:
    runner = FakeRunner([0, 0])
    pusher = FakePusher([0, 0])
    code, out = run_daemon(**_base_kwargs(
        runner, pusher=pusher, max_cycles=2,
        auto_push=True, yes_push=True,
        push_remote="origin", push_branch="main", allow_sensitive_push=False,
    ))
    assert_true(code == 0, f"all-GREEN pushed cycles should succeed, got {code}")
    assert_true(len(pusher.calls) == 2, f"expected a push per GREEN cycle, got {len(pusher.calls)}")
    first = pusher.calls[0]
    assert_true(first.get("remote") == "origin", f"remote must pass through, got {first}")
    assert_true(first.get("branch") == "main", f"branch must pass through, got {first}")
    assert_true(first.get("allow_sensitive") is False, f"sensitive flag must pass through, got {first}")
    assert_true("push: ENABLED" in out, "banner must announce push ENABLED")


def test_push_failure_stops_daemon_fail_closed() -> None:
    runner = FakeRunner([0, 0, 0])
    pusher = FakePusher([2])            # the push is refused/fails on the first cycle
    code, out = run_daemon(**_base_kwargs(
        runner, pusher=pusher, max_cycles=3, auto_push=True, yes_push=True))
    assert_true(code == 2, f"a refused push must stop the daemon with its code, got {code}")
    assert_true(len(runner.calls) == 1, "daemon must stop after the failing push cycle")
    assert_true(len(pusher.calls) == 1, "the push was attempted exactly once before stopping")
    assert_true("STOPS fail-closed" in out, "a fail-closed push stop must be reported")


def test_push_systemexit_treated_as_failure() -> None:
    runner = FakeRunner([0, 0])
    pusher = FakePusher([SystemExit(2)])
    code, out = run_daemon(**_base_kwargs(
        runner, pusher=pusher, max_cycles=2, auto_push=True, yes_push=True))
    assert_true(code == 2, f"a pusher SystemExit must stop the daemon with its code, got {code}")
    assert_true(len(runner.calls) == 1, "daemon must stop after the SystemExit push")


def test_push_rechecks_stop_lock_before_pushing() -> None:
    # STOP.lock is absent at the pre-cycle check but appears before the push.
    state = {"n": 0}

    def flaky_stop():
        state["n"] += 1
        return state["n"] >= 2          # 1st call (pre-cycle) False, 2nd (pre-push) True

    runner = FakeRunner([0])
    pusher = FakePusher([0])
    kw = _base_kwargs(runner, pusher=pusher, max_cycles=1, auto_push=True, yes_push=True)
    kw["is_stopped"] = flaky_stop
    code, out = run_daemon(**kw)
    assert_true(code not in (0, None), f"a STOP.lock before push must fail closed, got {code}")
    assert_true(len(runner.calls) == 1, "the GREEN cycle ran before the pre-push STOP.lock check")
    assert_true(pusher.calls == [], "no push may run once STOP.lock is seen before the push")


def test_source_no_model_or_network_and_no_keys() -> None:
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the daemon")
    src = (AI_RELAY / "relay_daemon.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "OPENAI_API_KEY",
                   "ANTHROPIC_API_KEY", "import requests", "import urllib",
                   "import http.client", "socket.", "import subprocess", "subprocess."):
        assert_true(banned not in src, f"relay_daemon.py must not reference {banned!r}")


def test_no_production_source_modified() -> None:
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        AI_RELAY / "autonomous_runner.py",
        AI_RELAY / "relay_daemon.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    runner = FakeRunner([0])
    run_daemon(**_base_kwargs(runner, max_cycles=1))
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")


def main() -> None:
    # Ensure no real keys are needed for any test.
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    tests = [
        test_default_is_dry_run,
        test_real_review_passed_through,
        test_runs_multiple_cycles_and_sleeps,
        test_max_cycles_clamped_to_cap,
        test_max_cycles_below_one_fails_closed,
        test_nonzero_runner_result_stops_and_propagates,
        test_runner_systemexit_treated_as_failure,
        test_stop_lock_before_cycle_fails_closed,
        test_runtime_budget_stops_before_new_cycle,
        test_negative_runtime_fails_closed,
        test_negative_interval_fails_closed,
        test_argv_carries_runner_flags,
        test_build_runner_argv_default_is_minimal_and_unbilled,
        test_push_disabled_by_default,
        test_auto_push_requires_yes_push,
        test_auto_push_pushes_each_green_cycle,
        test_push_failure_stops_daemon_fail_closed,
        test_push_systemexit_treated_as_failure,
        test_push_rechecks_stop_lock_before_pushing,
        test_source_no_model_or_network_and_no_keys,
        test_no_production_source_modified,
    ]

    passed = 0
    try:
        for test in tests:
            test()
            print(f"PASS {test.__name__}")
            passed += 1
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    print(f"ALL PASS ({passed}/{len(tests)})")


if __name__ == "__main__":
    main()
