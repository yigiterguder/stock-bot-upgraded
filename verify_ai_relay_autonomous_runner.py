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
 11. no SDK import / OpenAI-key use / shell; the Claude child env strips the
     Anthropic API-auth vars by default (--allow-claude-api-env keeps them) and no
     secret value is ever printed
 12. the runner can never push (allowlist rejects git push/commit/add)
 13. running the verifier modifies no production source file
 14. Claude CLI resolution is Windows-safe:
       * default resolves claude.cmd on simulated Windows when available
       * a .ps1 shim is never selected before claude.cmd (nor auto-selected at all)
       * --claude-cmd overrides the env var and the default
       * AI_RELAY_CLAUDE_CMD overrides the default
       * a missing configured command fails closed with the exact attempted path
       * an unsupported configured command (no non-interactive mode) fails closed
 15. the run is edit-capable and no-op-proof:
       * the Claude command includes --permission-mode acceptEdits by default
       * --claude-permission-mode default / plan are allowed; bad values fail closed
       * a permission-skipping mode is never used (source-scanned + allowlist)
       * Claude rc=0 with no git change (no commit, clean tree) fails closed
       * Claude rc=0 with a real git change proceeds to verifiers/analysis/pipeline
       * Claude stdout/stderr are written under ai_relay/tasks/ and tailed on failure
 16. the changed-file policy is enforced before verifiers/analysis/pipeline:
       * Allowed files: BOT_WORK_QUEUE.md + changed BOT_WORK_QUEUE.md proceeds
       * Allowed files: BOT_WORK_QUEUE.md + changed PROJECT_STATUS.md fails closed
       * a Forbidden: entry fails closed (and takes precedence over Allowed)
       * a missing Allowed files section fails closed for non-runtime repo changes
       * out-of-policy changes never reach the verifiers or the relay pipeline
 17. untracked directories cannot evade the changed-file policy:
       * changed_files lists untracked files individually (git --untracked-files=all)
       * a collapsed 'dir/' entry that still reaches the policy fails closed
       * a forbidden file created inside an otherwise-allowed untracked dir is denied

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


# The shared prompts declare an Allowed files: list so the changed-file policy is
# satisfied by the default mocked change (BOT_WORK_QUEUE.md) and the tests can
# exercise their intended verdict/no-op/env behaviour.
_ALLOWED_SECTION = "\nAllowed files:\n- BOT_WORK_QUEUE.md\n"

GREEN_PROMPT = (
    "# Claude Code — Next Action\n\nRelay verdict: GREEN — recommended action: PROCEED.\n"
    "## Instruction\nContinue with the next smallest GREEN task only.\n"
    + _ALLOWED_SECTION
)
YELLOW_PROMPT = (
    "Relay verdict: YELLOW — recommended action: HOLD.\n## Instruction\nSTOP and ask the user.\n"
    + _ALLOWED_SECTION
)
RED_PROMPT = (
    "Relay verdict: RED — recommended action: ESCALATE.\n## Instruction\nHARD STOP.\n"
    + _ALLOWED_SECTION
)

# small mocked verifier list (keeps the loop fast; real discovery is patched out)
_FAKE_VERIFIERS = [Path("verify_a.py"), Path("verify_b.py")]


def reset() -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    NEXT_PROMPT.unlink(missing_ok=True)
    ar.CLAUDE_STDOUT_LOG.unlink(missing_ok=True)
    ar.CLAUDE_STDERR_LOG.unlink(missing_ok=True)


def write_prompt(text: str) -> None:
    TASKS.mkdir(parents=True, exist_ok=True)
    NEXT_PROMPT.write_text(text, encoding="utf-8")


def _cp(cmd, rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)


def make_raw_run(*, help_text="usage\n  --print  Print mode", help_rc=0,
                 claude_missing=False, claude_rc=0, verifier_rc=0, fail_verifier=None,
                 analysis_rc=0, pipeline_rc=0, shownext_rc=0, git_status="",
                 claude_makes_changes=True, claude_change_kind="commit",
                 changed_paths=("BOT_WORK_QUEUE.md",),
                 claude_stdout="claude done", claude_stderr="", record=None,
                 claude_env_record=None):
    """Build a _raw_run replacement covering every allowlisted command.

    Git state is modelled statefully so the runner's before/after no-op check can
    be exercised. By default a successful Claude run *commits* its work: the tree
    stays clean (``git status`` empty) but HEAD advances (``git log`` sha changes).
    ``claude_change_kind="worktree"`` instead leaves the tree dirty after Claude;
    ``claude_makes_changes=False`` models a no-op run (HEAD unchanged, tree clean).
    """
    state = {"commits": 0, "claude_ran": False}

    def fake(cmd, **kwargs):
        if record is not None:
            record.append(list(cmd))
        c0 = cmd[0]
        if c0 == ar.CLAUDE_BIN:
            if claude_missing:
                raise FileNotFoundError(c0)
            if claude_env_record is not None:
                claude_env_record.append(dict(kwargs.get("env") or {}))
            if cmd[1:] == ["--help"]:
                return _cp(cmd, help_rc, stdout=help_text)
            state["claude_ran"] = True
            if claude_rc == 0 and claude_makes_changes and claude_change_kind == "commit":
                state["commits"] += 1            # Claude committed: HEAD advances
            return _cp(cmd, claude_rc, stdout=claude_stdout, stderr=claude_stderr)
        if c0 == "git":
            sub = cmd[1]
            if sub == "status":
                # after a worktree-style edit the tree is dirty (the changed paths
                # appear as ' M <path>'); otherwise it reflects the pre-Claude
                # status param (clean for most tests).
                if (state["claude_ran"] and claude_makes_changes
                        and claude_change_kind == "worktree"):
                    return _cp(cmd, 0, stdout="".join(f" M {p}\n" for p in changed_paths))
                return _cp(cmd, 0, stdout=git_status)
            if sub == "log":
                return _cp(cmd, 0, stdout=f"sha{state['commits']}\n")
            if sub == "diff":
                # name-only changed-file listings used by the changed-file policy.
                if not (state["claude_ran"] and claude_makes_changes):
                    return _cp(cmd, 0, stdout="")
                args = cmd[2:]
                two_shas = sum(1 for a in args if a.startswith("sha")) >= 2
                names = "".join(f"{p}\n" for p in changed_paths)
                if claude_change_kind == "commit":
                    # committed changes appear only in the before..after range diff
                    return _cp(cmd, 0, stdout=names if two_shas else "")
                # worktree: unstaged name-only diff only (not --cached / range)
                if "--cached" in args or two_shas:
                    return _cp(cmd, 0, stdout="")
                return _cp(cmd, 0, stdout=names)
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


def _verifier_cmds(record):
    return [c for c in record if ar._is_python(c[0]) and len(c) > 1
            and os.path.basename(c[1]).startswith("verify_")]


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
    # Note: the runner *does* reference the Anthropic API-auth var NAMES in order to
    # strip them from the Claude child env (see test_default_strips_anthropic_api_env);
    # what must never appear is an SDK import, OpenAI key use, a shell, or a
    # permission-skipping flag.
    for banned in ("import openai", "import anthropic", "OPENAI_API_KEY",
                   "shell=True", "--dangerously-skip-permissions", "bypassPermissions"):
        assert_true(banned not in src, f"runner must not reference {banned!r}")
    # the runner can never push or otherwise mutate git
    for bad in (["git", "push"], ["git", "commit", "-m", "x"], ["git", "add", "."],
                ["git", "push", "origin", "main"]):
        assert_true(not ar._is_allowed(bad), f"allowlist must reject mutating git: {bad}")
    reset()


def test_allowlist_rejects_arbitrary_and_unknown() -> None:
    for bad in (["rm", "-rf", "."], ["curl", "http://x"], ["bash", "-c", "x"],
                [sys.executable, "evil.py"], [sys.executable, str(ar.PIPELINE), "--real"],
                [sys.executable, str(ar.OPERATOR), "status"],
                # permission-skipping / unsafe Claude invocations are rejected
                [ar.CLAUDE_BIN, "--print", "--dangerously-skip-permissions", "hi"],
                [ar.CLAUDE_BIN, "--print", "--permission-mode", "bypassPermissions", "hi"],
                [ar.CLAUDE_BIN, "--print", "--permission-mode", "nonsense", "hi"],
                [ar.CLAUDE_BIN, "--print", "--some-other-flag", "x", "hi"]):
        assert_true(not ar._is_allowed(bad), f"allowlist must reject: {bad}")
    for good in ([ar.CLAUDE_BIN, "--help"], [ar.CLAUDE_BIN, "--print", "hi"],
                 ["git", "status", "--short"], ["git", "log", "-1", "--format=%H"],
                 [sys.executable, "run_analysis.py"], [sys.executable, "verify_x.py"],
                 [sys.executable, str(ar.PIPELINE), "--yes-real"],
                 [sys.executable, str(ar.OPERATOR), "show-next"],
                 [ar.CLAUDE_BIN, "--print", "--permission-mode", "acceptEdits", "hi"],
                 [ar.CLAUDE_BIN, "--print", "--permission-mode", "plan", "hi"],
                 [ar.CLAUDE_BIN, "--print", "--permission-mode", "default", "hi"]):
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


# --------------------------------------------------------------------------- #
# Windows-safe Claude CLI resolution
# --------------------------------------------------------------------------- #
def _which_from(mapping):
    """Build a shutil.which replacement backed by a {name: resolved-path} dict."""
    return lambda name: mapping.get(name)


def test_default_resolves_claude_cmd_on_windows() -> None:
    which = _which_from({
        "claude.cmd": r"C:\Users\x\AppData\Roaming\npm\claude.cmd",
        "claude.exe": r"C:\Users\x\AppData\Roaming\npm\claude.exe",
        "claude": r"C:\Users\x\AppData\Roaming\npm\claude",
    })
    resolved = ar.resolve_claude_command(None, is_windows=True, which=which)
    assert_true(resolved == r"C:\Users\x\AppData\Roaming\npm\claude.cmd",
                f"Windows default must resolve claude.cmd first, got {resolved!r}")

    # non-Windows keeps the plain default (no PATH probing surprises)
    resolved_nix = ar.resolve_claude_command(None, is_windows=False, which=which)
    assert_true(resolved_nix == ar.DEFAULT_CLAUDE_CMD,
                f"non-Windows must use the default command, got {resolved_nix!r}")


def test_ps1_not_selected_before_cmd() -> None:
    # claude.cmd present and the bare `claude` lookup yields a .ps1 -> pick .cmd
    which_both = _which_from({
        "claude.cmd": r"C:\npm\claude.cmd",
        "claude": r"C:\npm\claude.ps1",
    })
    resolved = ar.resolve_claude_command(None, is_windows=True, which=which_both)
    assert_true(resolved == r"C:\npm\claude.cmd",
                f".cmd must be preferred over a .ps1 shim, got {resolved!r}")

    # only a .ps1 is discoverable -> it must NOT be auto-selected; fall to default
    which_ps1 = _which_from({"claude": r"C:\npm\claude.ps1"})
    resolved_ps1 = ar.resolve_claude_command(None, is_windows=True, which=which_ps1)
    assert_true(resolved_ps1 == ar.DEFAULT_CLAUDE_CMD,
                f"a .ps1 shim must never be auto-selected, got {resolved_ps1!r}")


def test_claude_cmd_flag_overrides_env_and_default() -> None:
    env = {ar.CLAUDE_CMD_ENV: "from-env-claude"}
    which = _which_from({
        "from-cli-claude": r"C:\bin\from-cli-claude.exe",
        "from-env-claude": r"C:\bin\from-env-claude.exe",
        "claude.cmd": r"C:\npm\claude.cmd",
    })
    resolved = ar.select_claude_command("from-cli-claude", env=env, is_windows=True, which=which)
    assert_true(resolved == "from-cli-claude",
                f"--claude-cmd must win over env/default, got {resolved!r}")


def test_env_var_overrides_default() -> None:
    env = {ar.CLAUDE_CMD_ENV: "from-env-claude"}
    which = _which_from({
        "from-env-claude": r"C:\bin\from-env-claude.exe",
        "claude.cmd": r"C:\npm\claude.cmd",
    })
    resolved = ar.select_claude_command(None, env=env, is_windows=True, which=which)
    assert_true(resolved == "from-env-claude",
                f"AI_RELAY_CLAUDE_CMD must override auto-detect/default, got {resolved!r}")

    # with neither flag nor env, auto-detect/default applies
    resolved_auto = ar.select_claude_command(None, env={}, is_windows=True, which=which)
    assert_true(resolved_auto == r"C:\npm\claude.cmd",
                f"with no override, auto-detect must apply, got {resolved_auto!r}")


def test_missing_configured_command_fails_closed_with_path() -> None:
    # explicit path that does not exist on disk -> fail closed, attempted path shown
    missing_path = str(AI_RELAY / "definitely_missing_claude.cmd")
    code, out = run_main(["--claude-cmd", missing_path], make_raw_run())
    assert_true(code not in (0, None), f"missing configured path must fail closed, got {code}")
    assert_true(missing_path in out, "the exact attempted path must be reported")
    assert_true("not found" in out.lower(), "must say the configured command was not found")

    # bare command not on PATH -> fail closed, attempted command shown
    which_none = _which_from({})
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            ar.resolve_claude_command("totally-missing-claude", is_windows=True, which=which_none)
        raise AssertionError("a missing bare command must fail closed")
    except SystemExit as exc:
        assert_true(exc.code not in (0, None), "missing bare command must exit non-zero")
    assert_true("totally-missing-claude" in buf.getvalue(),
                "the exact attempted command must be reported")
    reset()


def test_unsupported_configured_command_fails_closed() -> None:
    # an existing file used as the Claude command, but its --help exposes no
    # non-interactive mode -> capability detection fails closed (never faked).
    existing = str(AI_RELAY / "autonomous_runner.py")  # a real file -> passes existence
    rec: list = []
    code, out = run_main(["--claude-cmd", existing],
                         make_raw_run(help_text="usage: claude [options]\n  --version",
                                      record=rec))
    assert_true(code not in (0, None), f"unsupported configured command must fail closed, got {code}")
    assert_true("no supported non-interactive" in out.lower(),
                "must report the missing non-interactive capability")
    assert_true(_claude_cmds(rec) == [], "no Claude run without a supported mode")
    reset()


# --------------------------------------------------------------------------- #
# edit-capable permission mode + no-op detection
# --------------------------------------------------------------------------- #
def test_default_includes_accept_edits_permission_mode() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(record=rec))
    assert_true(code == 0, f"default GREEN run should succeed, got {code}")
    claude = _claude_cmds(rec)
    assert_true(len(claude) == 1, "exactly one Claude run expected")
    cmd = claude[0]
    assert_true("--permission-mode" in cmd and "acceptEdits" in cmd,
                f"default Claude run must include --permission-mode acceptEdits, got {cmd}")
    # the flag/value must be adjacent and acceptEdits the default
    idx = cmd.index("--permission-mode")
    assert_true(cmd[idx + 1] == "acceptEdits",
                "default permission mode must be acceptEdits")
    reset()


def test_permission_mode_default_is_allowed() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main(["--claude-permission-mode", "default"], make_raw_run(record=rec))
    assert_true(code == 0, f"permission-mode default should be accepted, got {code}")
    cmd = _claude_cmds(rec)[0]
    assert_true(cmd[cmd.index("--permission-mode") + 1] == "default",
                "permission-mode default must be passed through")
    reset()


def test_permission_mode_plan_allowed_but_noop_fails_closed() -> None:
    # plan mode makes no edits -> the no-op detector must fail closed.
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main(["--claude-permission-mode", "plan"],
                         make_raw_run(claude_makes_changes=False, record=rec))
    assert_true(code not in (0, None), f"a plan-mode no-op must fail closed, got {code}")
    assert_true("made no changes" in out.lower(),
                "the no-op failure message must be printed")
    cmd = _claude_cmds(rec)[0]
    assert_true(cmd[cmd.index("--permission-mode") + 1] == "plan",
                "permission-mode plan must be passed through")
    # the pipeline/verifiers must NOT have run after a no-op Claude run
    assert_true(_pipeline_cmds(rec) == [], "no re-evaluation may happen on a no-op")
    reset()


def test_bad_permission_mode_fails_closed() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main(["--claude-permission-mode", "bypassPermissions"],
                         make_raw_run(record=rec))
    assert_true(code not in (0, None), f"a permission-skipping mode must fail closed, got {code}")
    assert_true("unsupported" in out.lower() and "permission-mode" in out.lower(),
                "must report the unsupported permission mode")
    assert_true(_claude_cmds(rec) == [], "Claude must not run with a rejected permission mode")
    reset()


def test_noop_run_fails_closed_even_if_pipeline_would_be_green() -> None:
    # Claude exits 0 but changes nothing: a GREEN next-prompt must NOT rescue it.
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(claude_makes_changes=False, record=rec))
    assert_true(code not in (0, None), f"a no-op Claude run must fail closed, got {code}")
    assert_true("made no changes" in out.lower(), "no-op message expected")
    assert_true(str(ar.CLAUDE_STDOUT_LOG) in out, "the full-log path must be reported")
    assert_true(_pipeline_cmds(rec) == [],
                "relay pipeline must not run (and cannot rescue) a no-op")
    reset()


def test_real_change_proceeds_to_pipeline() -> None:
    # a working-tree edit (no commit) is a real change -> proceed to re-evaluation.
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(claude_change_kind="worktree", record=rec))
    assert_true(code == 0, f"a real worktree change should proceed, got {code}")
    assert_true(_pipeline_cmds(rec), "the relay pipeline must run after a real change")
    assert_true("running verifiers" in out.lower(),
                "the runner must announce it is re-evaluating after real changes")
    reset()


def test_claude_logs_written_under_tasks() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    code, _ = run_main([], make_raw_run(claude_stdout="STDOUT-MARKER\nmore",
                                        claude_stderr="STDERR-MARKER"))
    assert_true(code == 0, f"GREEN run should succeed, got {code}")
    assert_true(ar.CLAUDE_STDOUT_LOG.parent == ar.TASKS, "stdout log must live under tasks/")
    assert_true(ar.CLAUDE_STDERR_LOG.parent == ar.TASKS, "stderr log must live under tasks/")
    assert_true(ar.CLAUDE_STDOUT_LOG.exists() and ar.CLAUDE_STDERR_LOG.exists(),
                "Claude stdout/stderr logs must be written")
    assert_true("STDOUT-MARKER" in ar.CLAUDE_STDOUT_LOG.read_text(encoding="utf-8"),
                "stdout log must contain Claude stdout")
    assert_true("STDERR-MARKER" in ar.CLAUDE_STDERR_LOG.read_text(encoding="utf-8"),
                "stderr log must contain Claude stderr")
    reset()


def test_failed_claude_prints_safe_tail() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    code, out = run_main([], make_raw_run(claude_rc=3, claude_stdout="OUT-TAIL-LINE",
                                          claude_stderr="ERR-TAIL-LINE"))
    assert_true(code not in (0, None), f"a non-zero Claude rc must fail closed, got {code}")
    assert_true("OUT-TAIL-LINE" in out and "ERR-TAIL-LINE" in out,
                "a safe stdout/stderr tail must be printed on failure")
    assert_true(str(ar.CLAUDE_STDOUT_LOG) in out, "the full-log path must be reported on failure")
    reset()


# --------------------------------------------------------------------------- #
# Anthropic API-auth env stripping (force Claude subscription/session auth)
# --------------------------------------------------------------------------- #
_SECRET_VALUES = {
    "ANTHROPIC_API_KEY": "sk-ant-SECRET-KEY-VALUE",
    "ANTHROPIC_AUTH_TOKEN": "SECRET-AUTH-TOKEN-VALUE",
    "ANTHROPIC_BASE_URL": "https://secret.example.invalid/v1",
}


@contextlib.contextmanager
def anthropic_api_env():
    """Temporarily set the Anthropic API-auth env vars to known secret values."""
    saved = {k: os.environ.get(k) for k in _SECRET_VALUES}
    try:
        for k, v in _SECRET_VALUES.items():
            os.environ[k] = v
        yield
    finally:
        for k, original in saved.items():
            if original is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = original


def test_default_strips_anthropic_api_env() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    envs: list = []
    with anthropic_api_env():
        code, out = run_main([], make_raw_run(claude_env_record=envs))
    assert_true(code == 0, f"default GREEN run should succeed, got {code}")
    assert_true(envs, "the Claude child env must have been captured")
    for env in envs:
        for var in _SECRET_VALUES:
            assert_true(var not in env,
                        f"{var} must be stripped from the Claude child env by default")
    # the stripped NAMES may be logged, but no secret VALUE may ever be printed
    for secret in _SECRET_VALUES.values():
        assert_true(secret not in out, "a secret value must never be printed")
    reset()


def test_allow_claude_api_env_preserves() -> None:
    reset(); write_prompt(GREEN_PROMPT)
    envs: list = []
    with anthropic_api_env():
        code, out = run_main(["--allow-claude-api-env"], make_raw_run(claude_env_record=envs))
    assert_true(code == 0, f"--allow-claude-api-env GREEN run should succeed, got {code}")
    assert_true(envs, "the Claude child env must have been captured")
    for env in envs:
        for var in _SECRET_VALUES:
            assert_true(env.get(var) == _SECRET_VALUES[var],
                        f"{var} must be preserved with --allow-claude-api-env")
    # even when preserved in the child env, the value must not be printed
    for secret in _SECRET_VALUES.values():
        assert_true(secret not in out, "a secret value must never be printed")
    reset()


def test_non_claude_commands_keep_full_env() -> None:
    # Only the Claude child env is sanitized; the pipeline (which may need
    # OPENAI_API_KEY in real mode) and other commands keep the full environment.
    reset(); write_prompt(GREEN_PROMPT)

    pipeline_envs: list = []
    base_fake = make_raw_run()

    def fake(cmd, **kwargs):
        if ar._is_python(cmd[0]) and len(cmd) > 1 \
                and os.path.basename(cmd[1]) == "relay_pipeline.py":
            pipeline_envs.append(dict(kwargs.get("env") or {}))
        return base_fake(cmd, **kwargs)

    with anthropic_api_env():
        code, _ = run_main([], fake)
    assert_true(code == 0, f"GREEN run should succeed, got {code}")
    assert_true(pipeline_envs, "the relay pipeline must have run")
    for env in pipeline_envs:
        assert_true("ANTHROPIC_API_KEY" in env,
                    "non-Claude commands must keep the full env (not the sanitized one)")
    reset()


# --------------------------------------------------------------------------- #
# changed-file policy enforcement (Allowed files: / Forbidden:)
# --------------------------------------------------------------------------- #
_GREEN_NO_ALLOWED = (
    "Relay verdict: GREEN — recommended action: PROCEED.\n## Instruction\nGo.\n"
)


def test_policy_allowed_file_passes() -> None:
    # Allowed files: BOT_WORK_QUEUE.md  +  changed BOT_WORK_QUEUE.md  -> proceeds
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(changed_paths=("BOT_WORK_QUEUE.md",), record=rec))
    assert_true(code == 0, f"an allowed changed file should proceed, got {code}")
    assert_true(_pipeline_cmds(rec), "the relay pipeline must run for an allowed change")
    assert_true("within the allowed files list" in out.lower(),
                "the policy must confirm the change is allowed")
    reset()


def test_policy_unexpected_file_fails_before_verifiers() -> None:
    # Allowed files: BOT_WORK_QUEUE.md  +  changed PROJECT_STATUS.md  -> fail closed
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    code, out = run_main([], make_raw_run(changed_paths=("PROJECT_STATUS.md",), record=rec))
    assert_true(code not in (0, None), f"an unexpected changed file must fail closed, got {code}")
    assert_true("project_status.md" in out.lower(), "the offending file must be named")
    assert_true("allowed files" in out.lower(), "the violation must cite the Allowed files policy")
    assert_true(_verifier_cmds(rec) == [], "verifiers must NOT run after a policy violation")
    assert_true(_pipeline_cmds(rec) == [], "the relay pipeline must NOT run after a policy violation")
    reset()


def test_policy_multiple_unexpected_files_all_reported() -> None:
    # mirrors the observed bug: only BOT_WORK_QUEUE.md allowed, several others changed
    reset(); write_prompt(GREEN_PROMPT)
    rec: list = []
    extras = ("BOT_BUILD_START_REPORT.md", "PROJECT_STATUS.md", "README.md",
              "SAFETY_RECOVERY_AUDIT.md")
    code, out = run_main([], make_raw_run(changed_paths=extras, record=rec))
    assert_true(code not in (0, None), f"out-of-policy changes must fail closed, got {code}")
    for f in extras:
        assert_true(f.lower() in out.lower(), f"the policy must name the offending file {f}")
    assert_true(_pipeline_cmds(rec) == [], "no re-evaluation after out-of-policy changes")
    reset()


def test_policy_forbidden_file_fails() -> None:
    # Forbidden takes precedence even when the file is also in Allowed files.
    reset()
    write_prompt(
        "Relay verdict: GREEN — recommended action: PROCEED.\n## Instruction\nGo.\n"
        "\nAllowed files:\n- strategy_config.json\n- BOT_WORK_QUEUE.md\n"
        "\nForbidden:\n- strategy_config.json\n"
    )
    rec: list = []
    code, out = run_main([], make_raw_run(changed_paths=("strategy_config.json",), record=rec))
    assert_true(code not in (0, None), f"a forbidden changed file must fail closed, got {code}")
    assert_true("forbidden" in out.lower(), "the violation must cite the Forbidden policy")
    assert_true("strategy_config.json" in out.lower(), "the forbidden file must be named")
    assert_true(_pipeline_cmds(rec) == [], "no re-evaluation after a forbidden change")
    reset()


def test_policy_missing_allowed_fails_for_repo_changes() -> None:
    # No Allowed files section + a real repo change -> conservative default fails closed.
    reset(); write_prompt(_GREEN_NO_ALLOWED)
    rec: list = []
    code, out = run_main([], make_raw_run(changed_paths=("README.md",), record=rec))
    assert_true(code not in (0, None), f"missing Allowed files must fail closed, got {code}")
    assert_true("allowed files" in out.lower() and "conservative default" in out.lower(),
                "must report the missing Allowed files section / conservative default")
    assert_true("readme.md" in out.lower(), "the unexpected file must be named")
    assert_true(_pipeline_cmds(rec) == [], "no re-evaluation without an Allowed files list")
    reset()


def test_policy_missing_allowed_tolerates_runtime_artifacts() -> None:
    # No Allowed files section, but only ai_relay/tasks/ runtime artifacts changed.
    reset(); write_prompt(_GREEN_NO_ALLOWED)
    rec: list = []
    code, out = run_main(
        [], make_raw_run(changed_paths=("ai_relay/tasks/relay_action_summary.md",), record=rec))
    assert_true(code == 0, f"runtime-artifact-only change should proceed, got {code}")
    assert_true(_pipeline_cmds(rec), "the relay pipeline must run for a runtime-artifact-only change")
    reset()


def test_changed_files_enumerates_untracked_with_uall() -> None:
    # A bare `git status --porcelain` collapses an untracked directory into a
    # single 'dir/' entry; changed_files must request --untracked-files=all so the
    # files inside are enumerated and reach the file-level policy individually.
    rec: list = []

    def fake(cmd, **kwargs):
        rec.append(list(cmd))
        return _cp(cmd, 0, stdout="")

    with Patches(_raw_run=fake):
        ar.changed_files("", "")
    statuses = [c for c in rec if c[:2] == ["git", "status"]]
    assert_true(statuses, "changed_files must call git status")
    assert_true(all("--untracked-files=all" in c for c in statuses),
                "git status must pass --untracked-files=all to expand untracked dirs")
    reset()


def test_changed_files_collects_expanded_untracked_paths() -> None:
    # With -uall git lists each untracked file under a new directory individually;
    # changed_files must surface every one of them (not the collapsed 'dir/').
    untracked = ["docs/new/readme.md", "docs/new/sub/notes.txt"]

    def fake(cmd, **kwargs):
        if cmd[:2] == ["git", "status"]:
            return _cp(cmd, 0, stdout="".join(f"?? {p}\n" for p in untracked))
        return _cp(cmd, 0, stdout="")          # diffs add nothing here

    with Patches(_raw_run=fake):
        files = ar.changed_files("", "")
    for p in untracked:
        assert_true(p in files, f"expanded untracked file must be collected: {p}")
    assert_true(not any(f.endswith("/") for f in files),
                "no collapsed directory entry should survive enumeration")
    reset()


def test_policy_collapsed_directory_entry_fails_closed() -> None:
    # Defence in depth: a trailing-slash directory entry must never be evaluated
    # as a single file, even when an Allowed directory entry would match it.
    prompt = ("Relay verdict: GREEN — recommended action: PROCEED.\n"
              "Allowed files:\n- docs/\n")
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            ar.enforce_changed_file_policy(prompt, {"docs/subdir/"})
        raise AssertionError("a collapsed directory entry must fail closed")
    except SystemExit as exc:
        assert_true(exc.code not in (0, None), "a directory entry must exit non-zero")
    out = buf.getvalue()
    assert_true("directory" in out.lower(),
                "the violation must explain a directory entry was refused")
    reset()


def test_policy_forbidden_inside_untracked_dir_now_caught() -> None:
    # The point of -uall: a forbidden file created inside an otherwise-allowed
    # untracked directory is now enumerated and denied (previously it was hidden
    # behind the collapsed 'dir/' entry and slipped past Forbidden).
    prompt = ("Relay verdict: GREEN — recommended action: PROCEED.\n"
              "Allowed files:\n- docs/\n"
              "Forbidden:\n- docs/secret.py\n")
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            ar.enforce_changed_file_policy(
                prompt, {"docs/readme.md", "docs/secret.py"})
        raise AssertionError("a forbidden file inside an untracked dir must fail closed")
    except SystemExit as exc:
        assert_true(exc.code not in (0, None), "the forbidden file must exit non-zero")
    out = buf.getvalue()
    assert_true("forbidden" in out.lower(), "the violation must cite the Forbidden policy")
    assert_true("docs/secret.py" in out.lower(), "the forbidden file must be named")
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
        test_default_resolves_claude_cmd_on_windows,
        test_ps1_not_selected_before_cmd,
        test_claude_cmd_flag_overrides_env_and_default,
        test_env_var_overrides_default,
        test_missing_configured_command_fails_closed_with_path,
        test_unsupported_configured_command_fails_closed,
        test_default_includes_accept_edits_permission_mode,
        test_permission_mode_default_is_allowed,
        test_permission_mode_plan_allowed_but_noop_fails_closed,
        test_bad_permission_mode_fails_closed,
        test_noop_run_fails_closed_even_if_pipeline_would_be_green,
        test_real_change_proceeds_to_pipeline,
        test_claude_logs_written_under_tasks,
        test_failed_claude_prints_safe_tail,
        test_default_strips_anthropic_api_env,
        test_allow_claude_api_env_preserves,
        test_non_claude_commands_keep_full_env,
        test_policy_allowed_file_passes,
        test_policy_unexpected_file_fails_before_verifiers,
        test_policy_multiple_unexpected_files_all_reported,
        test_policy_forbidden_file_fails,
        test_policy_missing_allowed_fails_for_repo_changes,
        test_policy_missing_allowed_tolerates_runtime_artifacts,
        test_changed_files_enumerates_untracked_with_uall,
        test_changed_files_collects_expanded_untracked_paths,
        test_policy_collapsed_directory_entry_fails_closed,
        test_policy_forbidden_inside_untracked_dir_now_caught,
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
