"""Permanent guard: tests must never touch protected runtime artifacts.

BACKGROUND
    Three test modules were writing fixture data straight into the live
    paper-trading state file in the repo root:

        tests/test_p0a_protection_state.py      20 writes across  9 tests
        tests/test_phase1_entry_boundary.py      2 writes in       1 test
                                               + 3 execution-journal appends
        tests/test_phase1_idempotency.py         2 writes in       1 test

    Two production call chains reach the real file, and NEITHER accepts an
    injected saver, so the module-level path constant is the only seam:

        protection.resolve_unprotected_position
          -> protection._latch_critical
          -> safety_latch.critical_entry_block
          -> paper_state.quarantine_pending_entries(state, reason)
          -> paper_state.save_paper_trade_state(state)
          -> open(PAPER_TRADE_STATE_FILE + ".tmp", "w") + os.replace(...)

        entry_barrier.bootstrap
          -> entry_barrier._bootstrap_locked
          -> paper_state.quarantine_pending_entries(state, reason)
          -> (same tail)

    ``PAPER_TRADE_STATE_FILE`` and ``state.journal.EXECUTION_LOG_FILE`` are
    RELATIVE module-level constants, so they resolve against the CWD - the repo
    root under pytest. The fix redirects both constants inside each module's
    Env context manager.

WHAT THIS FILE GUARDS
    Not "restore the file afterwards" - the tests must never touch it in the
    first place. These checks hash every protected artifact before and after
    running the formerly offending modules and require byte-identity, and they
    catch creation, deletion, mutation, and equal-length rewrites alike.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import pytest
except ImportError:                                   # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


# Runtime/config artifacts a test must never create, delete, or modify.
# CLAUDE_HANDOFF.md §13 lists these as "never rewrite" data artifacts.
PROTECTED_ARTIFACTS = (
    "paper_trade_state_stock_1h.json",
    "closed_trades.csv",
    "strategy_config.json",
    "bot_config.py",
    "execution_journal_stock_1h_v1.csv",
    # Phase 1A prospective telemetry. Currently ABSENT in a fresh checkout, and
    # fingerprint() treats "missing" as a distinct state, so a test that
    # created it would be caught immediately. Once production operation writes
    # it, the same guard preserves it byte-for-byte.
    "execution_telemetry_stock_1h_v1.jsonl",
)

# The modules that were leaking. Kept explicit so a regression names itself.
FORMERLY_OFFENDING = (
    "tests/test_p0a_protection_state.py",
    "tests/test_phase1_entry_boundary.py",
    "tests/test_phase1_idempotency.py",
)


def fingerprint(path):
    """(exists, size, sha256) - enough to catch an equal-looking rewrite.

    A MISSING file fingerprints as (False, None, None) rather than raising, so
    creating a previously-absent protected artifact is itself a detectable
    change.
    """
    p = Path(path)
    if not p.is_file():
        return (False, None, None)
    data = p.read_bytes()
    return (True, len(data), hashlib.sha256(data).hexdigest())


def snapshot(root=ROOT, names=PROTECTED_ARTIFACTS):
    return {name: fingerprint(Path(root) / name) for name in names}


def diff_snapshots(before, after):
    """Human-readable list of what changed. Empty list == byte-identical."""
    changes = []
    for name in sorted(set(before) | set(after)):
        b = before.get(name, (False, None, None))
        a = after.get(name, (False, None, None))
        if b == a:
            continue
        if not b[0] and a[0]:
            changes.append("%s: CREATED by the test run (was absent)" % name)
        elif b[0] and not a[0]:
            changes.append("%s: DELETED by the test run" % name)
        elif b[1] == a[1] and b[2] != a[2]:
            changes.append(
                "%s: REWRITTEN with the same length %s but different bytes "
                "(%s -> %s)" % (name, a[1], b[2][:12], a[2][:12]))
        else:
            changes.append(
                "%s: MODIFIED size %s -> %s, sha256 %s -> %s"
                % (name, b[1], a[1], (b[2] or "-")[:12], (a[2] or "-")[:12]))
    return changes


# Set in every child pytest this module spawns. The heavy guards below skip in
# the child, so a nested run can never recurse (or re-run the 49-verifier sweep
# inside an outer full-suite run, which is quadratic and blows the timeout).
GUARD_CHILD_ENV = "STOCK_BOT_ARTIFACT_GUARD_CHILD"

# Guard modules are the SUBJECT of a run, never part of the population under
# test - they spawn their own subprocesses.
GUARD_MODULES = ("tests/test_runtime_artifact_isolation.py",
                 "tests/test_verifier_artifact_isolation.py")


def in_guard_child():
    return os.environ.get(GUARD_CHILD_ENV) == "1"


def _run_pytest(targets, timeout=900):
    """Run pytest in a CHILD process so its writes are the ones we measure."""
    argv = [sys.executable, "-m", "pytest", *targets, "-q", "-p", "no:cacheprovider"]
    env = dict(os.environ)
    env[GUARD_CHILD_ENV] = "1"
    return subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True,
                          timeout=timeout, env=env)


# =========================================================================
# 1. the guard itself
# =========================================================================
def test_formerly_offending_modules_leave_protected_artifacts_untouched():
    """The core regression: run them, prove nothing in the repo root moved."""
    before = snapshot()
    completed = _run_pytest(list(FORMERLY_OFFENDING))
    after = snapshot()

    changes = diff_snapshots(before, after)
    assert_true(not changes,
                "the formerly offending modules mutated protected runtime "
                "artifacts:\n  " + "\n  ".join(changes))
    assert_true(completed.returncode == 0,
                "the modules must also still pass:\n%s\n%s"
                % (completed.stdout[-3000:], completed.stderr[-2000:]))


def test_full_suite_leaves_protected_artifacts_untouched():
    """Nothing anywhere in tests/ may touch a protected artifact.

    Runs the whole suite except the two guard modules, which spawn their own
    pytest/verifier subprocesses - including them would recurse and, via the
    49-verifier sweep, take quadratic time.
    """
    if in_guard_child():
        if pytest is not None:
            pytest.skip("nested guard child: the outer run already covers this")
        return
    before = snapshot()
    completed = _run_pytest(
        ["tests"] + ["--ignore=%s" % m for m in GUARD_MODULES])
    after = snapshot()

    changes = diff_snapshots(before, after)
    assert_true(not changes,
                "the test suite mutated protected runtime artifacts:\n  "
                + "\n  ".join(changes))
    assert_true(completed.returncode == 0,
                "the suite must pass:\n%s\n%s"
                % (completed.stdout[-3000:], completed.stderr[-2000:]))


# =========================================================================
# 2. the guard must actually detect each failure mode
# =========================================================================
def test_guard_detects_a_byte_change(tmp_path):
    target = tmp_path / "closed_trades.csv"
    target.write_text("a,b\n1,2\n", encoding="utf-8")
    before = snapshot(tmp_path, ("closed_trades.csv",))
    target.write_text("a,b\n1,3\n", encoding="utf-8")
    changes = diff_snapshots(before, snapshot(tmp_path, ("closed_trades.csv",)))
    assert_true(changes and "closed_trades.csv" in changes[0],
                "a byte change must be detected: %r" % (changes,))


def test_guard_detects_an_equal_length_rewrite(tmp_path):
    """The subtle case: same size, different content."""
    target = tmp_path / "strategy_config.json"
    target.write_text('{"mode": "paper"}', encoding="utf-8")
    before = snapshot(tmp_path, ("strategy_config.json",))
    target.write_text('{"mode": "PAPER"}', encoding="utf-8")   # identical length
    after = snapshot(tmp_path, ("strategy_config.json",))
    assert_true(before["strategy_config.json"][1] == after["strategy_config.json"][1],
                "precondition: the sizes must match")
    changes = diff_snapshots(before, after)
    assert_true(changes and "REWRITTEN with the same length" in changes[0],
                "an equal-length rewrite must be detected: %r" % (changes,))


def test_guard_detects_creation_of_a_missing_artifact(tmp_path):
    before = snapshot(tmp_path, ("paper_trade_state_stock_1h.json",))
    assert_true(before["paper_trade_state_stock_1h.json"] == (False, None, None),
                "precondition: the artifact must start absent")
    (tmp_path / "paper_trade_state_stock_1h.json").write_text("{}", encoding="utf-8")
    changes = diff_snapshots(
        before, snapshot(tmp_path, ("paper_trade_state_stock_1h.json",)))
    assert_true(changes and "CREATED" in changes[0],
                "creating a missing artifact must be detected: %r" % (changes,))


def test_guard_detects_deletion(tmp_path):
    target = tmp_path / "bot_config.py"
    target.write_text("GO_LIVE = False\n", encoding="utf-8")
    before = snapshot(tmp_path, ("bot_config.py",))
    target.unlink()
    changes = diff_snapshots(before, snapshot(tmp_path, ("bot_config.py",)))
    assert_true(changes and "DELETED" in changes[0],
                "deletion must be detected: %r" % (changes,))


def test_telemetry_artifact_is_guarded_including_the_missing_case():
    """The Phase 1A telemetry log must be protected even while absent."""
    name = "execution_telemetry_stock_1h_v1.jsonl"
    assert_true(name in PROTECTED_ARTIFACTS,
                "the telemetry log must be a protected artifact")
    state = fingerprint(ROOT / name)
    assert_true(state == (False, None, None) or state[0] is True,
                "fingerprint must express present/absent distinctly: %r" % (state,))
    # A test or verifier that CREATED it would register as a change.
    before = {name: (False, None, None)}
    after = {name: (True, 10, "deadbeef")}
    changes = diff_snapshots(before, after)
    assert_true(changes and "CREATED" in changes[0],
                "creating the telemetry log must be detected: %r" % changes)


def test_guard_covers_every_required_artifact():
    for required in ("paper_trade_state_stock_1h.json", "closed_trades.csv",
                     "strategy_config.json", "bot_config.py"):
        assert_true(required in PROTECTED_ARTIFACTS,
                    "%s must be a protected artifact" % required)


# =========================================================================
# 3. each formerly offending module writes ONLY inside tmp_path
# =========================================================================
TRACER = r'''
import builtins, json, os, sys, traceback
PROTECTED = %(protected)r
REPO = os.path.abspath(%(repo)r).replace("\\", "/").rstrip("/").lower()
OUT = %(out)r
hits = []
_open, _replace, _rename = builtins.open, os.replace, os.rename

def _check(kind, path):
    base = os.path.basename(str(path))
    name = None
    for p in PROTECTED:
        if base == p or base == p + ".tmp":
            name = p
    if not name:
        return
    resolved = os.path.abspath(str(path))
    d = os.path.dirname(resolved).replace("\\", "/").rstrip("/").lower()
    hits.append({"artifact": name, "path": resolved, "kind": kind,
                 "in_repo_root": d == REPO})

def o(file, mode="r", *a, **k):
    if any(c in str(mode) for c in ("w", "a", "x", "+")):
        _check("open(%%s)" %% mode, file)
    return _open(file, mode, *a, **k)

def r(src, dst, *a, **k):
    _check("os.replace", dst); return _replace(src, dst, *a, **k)

def n(src, dst, *a, **k):
    _check("os.rename", dst); return _rename(src, dst, *a, **k)

builtins.open, os.replace, os.rename = o, r, n

def pytest_sessionfinish(session, exitstatus):
    with _open(OUT, "w", encoding="utf-8") as f:
        json.dump(hits, f)
'''


def _trace_module_writes(module_path, tmp_path):
    """Run one test module under a write tracer; return the recorded hits."""
    plugin_dir = Path(tmp_path) / "tracer"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    out = plugin_dir / "hits.json"
    (plugin_dir / "artifact_write_tracer.py").write_text(
        TRACER % {"protected": list(PROTECTED_ARTIFACTS), "repo": str(ROOT),
                  "out": str(out)},
        encoding="utf-8")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(plugin_dir) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", module_path, "-q",
         "-p", "artifact_write_tracer", "-p", "no:cacheprovider"],
        cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=900)
    assert_true(completed.returncode == 0,
                "%s must pass under the tracer:\n%s\n%s"
                % (module_path, completed.stdout[-3000:],
                   completed.stderr[-2000:]))
    assert_true(out.is_file(),
                "the tracer produced no output for %s" % module_path)
    return json.loads(out.read_text(encoding="utf-8"))


def _assert_writes_only_in_tmp(module_path, tmp_path):
    hits = _trace_module_writes(module_path, tmp_path)
    leaked = [h for h in hits if h["in_repo_root"]]
    assert_true(not leaked,
                "%s wrote protected artifacts into the repo root:\n  %s"
                % (module_path,
                   "\n  ".join("%s via %s -> %s" % (h["artifact"], h["kind"],
                                                    h["path"])
                               for h in leaked)))
    return hits


def test_p0a_protection_state_writes_only_inside_tmp_path(tmp_path):
    hits = _assert_writes_only_in_tmp("tests/test_p0a_protection_state.py",
                                      tmp_path)
    assert_true(any(h["artifact"] == "paper_trade_state_stock_1h.json"
                    for h in hits),
                "precondition: this module must still exercise the paper-state "
                "writer (redirected), otherwise the test proves nothing")


def test_phase1_entry_boundary_writes_only_inside_tmp_path(tmp_path):
    hits = _assert_writes_only_in_tmp("tests/test_phase1_entry_boundary.py",
                                      tmp_path)
    # The paper-state redirect keeps the PRODUCTION basename inside tmp_path,
    # so the tracer still sees the write and can prove it landed outside the
    # repo root. (The journal redirect uses its own tmp filename, so it is
    # asserted at the source level by
    # test_every_env_redirects_the_execution_journal instead.)
    assert_true(any(h["artifact"] == "paper_trade_state_stock_1h.json"
                    for h in hits),
                "precondition: this module must still exercise the paper-state "
                "writer (redirected), otherwise the test proves nothing")


def test_every_env_redirects_the_execution_journal():
    """The journal is CWD-relative too; every Env must move it into tmp."""
    for module in FORMERLY_OFFENDING + ("tests/test_p0b_state_integrity.py",):
        source = (ROOT / module).read_text(encoding="utf-8")
        if "class Env" not in source:
            continue
        assert_true("EXECUTION_LOG_FILE" in source,
                    "%s defines an Env that never redirects "
                    "state.journal.EXECUTION_LOG_FILE" % module)


def test_phase1_idempotency_writes_only_inside_tmp_path(tmp_path):
    _assert_writes_only_in_tmp("tests/test_phase1_idempotency.py", tmp_path)


def test_p0b_state_integrity_writes_only_inside_tmp_path(tmp_path):
    """Was never a leaker (it chdirs into tmp_path) - pin that it stays so."""
    _assert_writes_only_in_tmp("tests/test_p0b_state_integrity.py", tmp_path)


# =========================================================================
# 4. the isolation seam itself
# =========================================================================
def test_every_env_redirects_the_paper_state_path():
    """A new Env that forgets the redirect must fail here, not in production."""
    for module in FORMERLY_OFFENDING + ("tests/test_p0b_state_integrity.py",):
        source = (ROOT / module).read_text(encoding="utf-8")
        if "class Env" not in source:
            continue
        redirected = ("PAPER_TRADE_STATE_FILE" in source
                      or "os.chdir" in source)
        assert_true(redirected,
                    "%s defines an Env that redirects neither "
                    "PAPER_TRADE_STATE_FILE nor the CWD" % module)


def test_paper_state_path_constant_is_still_the_only_seam():
    """If production grows a real injection point, revisit the Env patching."""
    source = (ROOT / "state" / "paper_state.py").read_text(encoding="utf-8")
    assert_true("PAPER_TRADE_STATE_FILE = " in source,
                "the module-level path constant must still exist")
    assert_true("def save_paper_trade_state(state):" in source,
                "save_paper_trade_state must still take only the state; if it "
                "gained a path/saver parameter, prefer injecting that instead")


def test_protected_artifacts_are_not_modified_by_importing_the_engine():
    """Merely importing the engine modules must not write anything."""
    before = snapshot()
    completed = subprocess.run(
        [sys.executable, "-c",
         "import state.paper_state, state.entry_barrier, execution.protection, "
         "execution.safety_latch, state.journal"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=300)
    assert_true(completed.returncode == 0,
                "the engine modules must import cleanly:\n%s"
                % completed.stderr[-2000:])
    changes = diff_snapshots(before, snapshot())
    assert_true(not changes,
                "importing the engine mutated protected artifacts:\n  "
                + "\n  ".join(changes))
