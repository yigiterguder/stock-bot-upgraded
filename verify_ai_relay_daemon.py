"""
Verifier for ai_relay/relay_daemon.py.

This verifier uses mocked runner/committer/pusher objects. It does not run
Claude, OpenAI, git, network, or broker code. It proves the relay daemon is
bounded, fail-closed, dry-run by default, and that unattended push requires a
real GREEN auto-commit first.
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


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


class FakeRunner:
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


class FakeCommitter:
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


class FakePusher:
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
    def __init__(self, step=0.0, start=0.0):
        self.t = start
        self.step = step

    def __call__(self):
        now = self.t
        self.t += self.step
        return now


def run_daemon(**kwargs):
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
        committer=FakeCommitter([0]),
        pusher=FakePusher([0]),
        sleep=_SILENT_SLEEP,
        clock=FakeClock(step=0.0),
        is_stopped=lambda: False,
        interval=0,
        max_runtime=0,
    )
    kw.update(over)
    return kw


def test_default_is_dry_run_and_no_commit_or_push() -> None:
    runner = FakeRunner([0])
    committer = FakeCommitter([0])
    pusher = FakePusher([0])
    code, out = run_daemon(**_base_kwargs(
        runner, committer=committer, pusher=pusher, max_cycles=1))
    assert_true(code == 0, f"default daemon should succeed, got {code}")
    assert_true(len(runner.calls) == 1, f"expected 1 cycle, got {len(runner.calls)}")
    assert_true("--real-review" not in runner.calls[0], "default must be DRY-RUN")
    assert_true(committer.calls == [], "default daemon must NOT auto-commit")
    assert_true(pusher.calls == [], "default daemon must NOT push")
    assert_true("DRY-RUN" in out, "banner must say DRY-RUN")
    assert_true("auto-commit: DISABLED" in out, "banner must show auto-commit disabled")
    assert_true("push: DISABLED" in out, "banner must show push disabled")


def test_real_review_passed_through() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=1, real_review=True))
    assert_true(code == 0, f"real-review daemon should run, got {code}")
    assert_true("--real-review" in runner.calls[0], "--real-review must pass through")
    assert_true("REAL (billed)" in out, "banner must announce billed run")


def test_runs_multiple_cycles_and_sleeps() -> None:
    runner = FakeRunner([0, 0, 0])
    sleeps: list[float] = []
    kw = _base_kwargs(runner, max_cycles=3, interval=120)
    kw["sleep"] = lambda s: sleeps.append(s)
    code, _out = run_daemon(**kw)
    assert_true(code == 0, f"all-GREEN multi-cycle should succeed, got {code}")
    assert_true(len(runner.calls) == 3, f"expected 3 cycles, got {len(runner.calls)}")
    assert_true(sleeps == [120, 120], f"expected sleeps between cycles only, got {sleeps}")


def test_max_cycles_clamped_to_cap() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=10_000))
    assert_true(code == 0, f"clamped daemon should still succeed, got {code}")
    assert_true(len(runner.calls) == rd.MAX_CYCLES_CAP,
                f"cycles must clamp to cap {rd.MAX_CYCLES_CAP}, got {len(runner.calls)}")
    assert_true("clamping" in out.lower(), "a clamp notice must be printed")


def test_invalid_bounds_fail_closed() -> None:
    for kwargs, label in [
        (dict(max_cycles=0), "max_cycles"),
        (dict(max_runtime=-1), "max_runtime"),
        (dict(interval=-5), "interval"),
    ]:
        runner = FakeRunner([0])
        call_kwargs = _base_kwargs(runner, max_cycles=1)
        call_kwargs.update(kwargs)
        code, _out = run_daemon(**call_kwargs)
        assert_true(code not in (0, None), f"{label} invalid value must fail closed")
        assert_true(runner.calls == [], f"no cycle may run with invalid {label}")


def test_nonzero_runner_result_stops_and_propagates() -> None:
    runner = FakeRunner([0, 2, 0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=3))
    assert_true(code == 2, f"daemon must propagate runner non-zero code, got {code}")
    assert_true(len(runner.calls) == 2, "daemon must stop after failing cycle")
    assert_true("STOPS fail-closed" in out, "fail-closed stop must be reported")


def test_runner_systemexit_treated_as_failure() -> None:
    runner = FakeRunner([SystemExit(2)])
    code, _out = run_daemon(**_base_kwargs(runner, max_cycles=3))
    assert_true(code == 2, f"runner SystemExit must stop daemon with its code, got {code}")
    assert_true(len(runner.calls) == 1, "daemon must stop after SystemExit cycle")


def test_stop_lock_before_cycle_fails_closed() -> None:
    runner = FakeRunner([0])
    code, out = run_daemon(**_base_kwargs(runner, max_cycles=3, is_stopped=lambda: True))
    assert_true(code not in (0, None), f"STOP.lock must fail closed, got {code}")
    assert_true(runner.calls == [], "no cycle may run while STOP.lock exists")
    assert_true("STOP.lock" in out, "STOP.lock reason must be reported")


def test_runtime_budget_stops_before_new_cycle() -> None:
    runner = FakeRunner([0, 0, 0])
    kw = _base_kwargs(runner, max_cycles=3, max_runtime=150)
    kw["clock"] = FakeClock(step=100.0)
    code, out = run_daemon(**kw)
    assert_true(code == 0, f"runtime-budget stop should be clean, got {code}")
    assert_true(len(runner.calls) == 1, f"only in-budget cycles may run, got {len(runner.calls)}")
    assert_true("budget" in out.lower(), "runtime-budget notice must be printed")


def test_argv_carries_runner_flags() -> None:
    runner = FakeRunner([0])
    code, _out = run_daemon(**_base_kwargs(
        runner, max_cycles=1, iterations_per_cycle=2,
        permission_mode="plan", claude_cmd="claude.cmd", allow_api_env=True,
    ))
    assert_true(code == 0, f"daemon should run, got {code}")
    argv = runner.calls[0]
    assert_true(argv[:2] == ["--max-iterations", "2"], f"iterations must lead argv, got {argv}")
    assert_true("--claude-permission-mode" in argv and "plan" in argv, f"permission not passed: {argv}")
    assert_true("--claude-cmd" in argv and "claude.cmd" in argv, f"claude-cmd not passed: {argv}")
    assert_true("--allow-claude-api-env" in argv, f"api-env flag not passed: {argv}")


def test_build_runner_argv_default_is_minimal_and_unbilled() -> None:
    argv = rd.build_runner_argv(
        real_review=False, iterations_per_cycle=1,
        permission_mode=rd.ar.DEFAULT_PERMISSION_MODE, claude_cmd=None, allow_api_env=False,
    )
    assert_true("--real-review" not in argv, "default argv must not be billed")
    assert_true("--allow-claude-api-env" not in argv, "default argv must strip API auth")
    assert_true(argv[:2] == ["--max-iterations", "1"], f"unexpected default argv: {argv}")


def test_auto_commit_commits_each_green_cycle() -> None:
    runner = FakeRunner([0, 0])
    committer = FakeCommitter([0, 0])
    pusher = FakePusher([0])
    code, out = run_daemon(**_base_kwargs(
        runner, committer=committer, pusher=pusher, max_cycles=2, auto_commit=True))
    assert_true(code == 0, f"all-GREEN committed cycles should succeed, got {code}")
    assert_true(len(committer.calls) == 2, f"expected commit per GREEN cycle, got {len(committer.calls)}")
    assert_true(pusher.calls == [], "auto_commit alone must not push")
    assert_true("auto-commit: ENABLED" in out, "banner must show auto-commit enabled")


def test_auto_commit_failure_stops_before_push() -> None:
    runner = FakeRunner([0, 0])
    committer = FakeCommitter([2])
    pusher = FakePusher([0])
    code, out = run_daemon(**_base_kwargs(
        runner, committer=committer, pusher=pusher, max_cycles=2,
        auto_commit=True, auto_push=True, yes_push=True))
    assert_true(code == 2, f"refused commit must stop daemon with its code, got {code}")
    assert_true(len(runner.calls) == 1, "daemon must stop after failed commit cycle")
    assert_true(len(committer.calls) == 1, "commit attempted exactly once")
    assert_true(pusher.calls == [], "push must not run after failed commit")
    assert_true("auto-commit returned" in out, "commit failure must be reported")


def test_auto_push_requires_auto_commit_and_yes_push() -> None:
    runner = FakeRunner([0])
    pusher = FakePusher([0])

    code, _out = run_daemon(**_base_kwargs(
        runner, pusher=pusher, max_cycles=1, auto_push=True, yes_push=True))
    assert_true(code not in (0, None), "--auto-push without --auto-commit must fail closed")
    assert_true(runner.calls == [], "no cycle may run when push enablement fails closed")
    assert_true(pusher.calls == [], "no push may run when enablement fails closed")

    runner2 = FakeRunner([0])
    pusher2 = FakePusher([0])
    code2, _out2 = run_daemon(**_base_kwargs(
        runner2, pusher=pusher2, max_cycles=1,
        auto_commit=True, auto_push=True, yes_push=False))
    assert_true(code2 not in (0, None), "--auto-push without --yes-push must fail closed")
    assert_true(runner2.calls == [], "no cycle may run when yes-push is missing")
    assert_true(pusher2.calls == [], "no push may run when yes-push is missing")


def test_auto_push_pushes_each_green_committed_cycle() -> None:
    runner = FakeRunner([0, 0])
    committer = FakeCommitter([0, 0])
    pusher = FakePusher([0, 0])
    code, out = run_daemon(**_base_kwargs(
        runner, committer=committer, pusher=pusher, max_cycles=2,
        auto_commit=True, auto_push=True, yes_push=True,
        push_remote="origin", push_branch="main", allow_sensitive_push=False,
    ))
    assert_true(code == 0, f"all-GREEN committed+pushed cycles should succeed, got {code}")
    assert_true(len(committer.calls) == 2, f"expected commit per GREEN cycle, got {len(committer.calls)}")
    assert_true(len(pusher.calls) == 2, f"expected push per GREEN cycle, got {len(pusher.calls)}")
    first = pusher.calls[0]
    assert_true(first.get("remote") == "origin", f"remote must pass through, got {first}")
    assert_true(first.get("branch") == "main", f"branch must pass through, got {first}")
    assert_true(first.get("allow_sensitive") is False, f"sensitive flag must pass through, got {first}")
    assert_true("push: ENABLED" in out, "banner must announce push ENABLED")


def test_push_failure_stops_daemon_fail_closed() -> None:
    runner = FakeRunner([0, 0, 0])
    committer = FakeCommitter([0, 0, 0])
    pusher = FakePusher([2])
    code, out = run_daemon(**_base_kwargs(
        runner, committer=committer, pusher=pusher, max_cycles=3,
        auto_commit=True, auto_push=True, yes_push=True))
    assert_true(code == 2, f"refused push must stop daemon with its code, got {code}")
    assert_true(len(runner.calls) == 1, "daemon must stop after failing push cycle")
    assert_true(len(committer.calls) == 1, "commit ran before push")
    assert_true(len(pusher.calls) == 1, "push attempted exactly once")
    assert_true("STOPS fail-closed" in out, "fail-closed push stop must be reported")


def test_push_systemexit_treated_as_failure() -> None:
    runner = FakeRunner([0, 0])
    committer = FakeCommitter([0])
    pusher = FakePusher([SystemExit(2)])
    code, _out = run_daemon(**_base_kwargs(
        runner, committer=committer, pusher=pusher, max_cycles=2,
        auto_commit=True, auto_push=True, yes_push=True))
    assert_true(code == 2, f"pusher SystemExit must stop daemon with its code, got {code}")
    assert_true(len(runner.calls) == 1, "daemon must stop after SystemExit push")


def test_push_rechecks_stop_lock_before_pushing() -> None:
    state = {"n": 0}

    def flaky_stop():
        state["n"] += 1
        return state["n"] >= 3  # pre-cycle False, pre-commit False, pre-push True

    runner = FakeRunner([0])
    committer = FakeCommitter([0])
    pusher = FakePusher([0])
    kw = _base_kwargs(
        runner, committer=committer, pusher=pusher, max_cycles=1,
        auto_commit=True, auto_push=True, yes_push=True)
    kw["is_stopped"] = flaky_stop
    code, out = run_daemon(**kw)
    assert_true(code not in (0, None), f"STOP.lock before push must fail closed, got {code}")
    assert_true(len(runner.calls) == 1, "the GREEN cycle ran before pre-push STOP.lock check")
    assert_true(len(committer.calls) == 1, "commit ran before pre-push STOP.lock check")
    assert_true(pusher.calls == [], "no push may run once STOP.lock is seen before push")


def test_auto_commit_path_classifier_blocks_protected_runtime_paths() -> None:
    blocked = [
        "stock_bot_1h.py",
        "strategy_config.json",
        "reports/live_readiness.json",
        "execution_journal_stock_1h_v1.csv",
        ".env",
        "broker/order_client.py",
        "risk/sizing.py",
    ]
    allowed = [
        "verify_aapl_safety_recovery.py",
        "ORDER_PROTECTION_PATH_AUDIT.md",
        "ai_relay/relay_daemon.py",
        "ai_relay/README.md",
    ]
    for path in blocked:
        assert_true(rd._is_protected_auto_commit_path(path), f"should block {path}")
    for path in allowed:
        assert_true(not rd._is_protected_auto_commit_path(path), f"should allow {path}")


def test_source_no_model_or_network_and_no_keys() -> None:
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the daemon")
    src = (AI_RELAY / "relay_daemon.py").read_text(encoding="utf-8")
    assert_true("--auto-commit" in src, "relay_daemon.py must expose --auto-commit")
    assert_true("git\", \"commit" in src or "commit" in src, "relay_daemon.py must contain commit path")
    for banned in (
        "import openai", "import anthropic", "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY", "import requests", "import urllib",
        "import http.client", "socket.",
    ):
        assert_true(banned not in src, f"relay_daemon.py must not reference {banned!r}")


def test_no_production_source_modified_by_default_daemon() -> None:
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
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    tests = [
        test_default_is_dry_run_and_no_commit_or_push,
        test_real_review_passed_through,
        test_runs_multiple_cycles_and_sleeps,
        test_max_cycles_clamped_to_cap,
        test_invalid_bounds_fail_closed,
        test_nonzero_runner_result_stops_and_propagates,
        test_runner_systemexit_treated_as_failure,
        test_stop_lock_before_cycle_fails_closed,
        test_runtime_budget_stops_before_new_cycle,
        test_argv_carries_runner_flags,
        test_build_runner_argv_default_is_minimal_and_unbilled,
        test_auto_commit_commits_each_green_cycle,
        test_auto_commit_failure_stops_before_push,
        test_auto_push_requires_auto_commit_and_yes_push,
        test_auto_push_pushes_each_green_committed_cycle,
        test_push_failure_stops_daemon_fail_closed,
        test_push_systemexit_treated_as_failure,
        test_push_rechecks_stop_lock_before_pushing,
        test_auto_commit_path_classifier_blocks_protected_runtime_paths,
        test_source_no_model_or_network_and_no_keys,
        test_no_production_source_modified_by_default_daemon,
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
