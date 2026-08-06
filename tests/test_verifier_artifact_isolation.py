"""Permanent guard: no verify_*.py script may touch a protected artifact.

BACKGROUND
    Four verifiers appended ENTRY_BARRIER_BOOTSTRAP rows to the PRODUCTION
    execution journal in the repo root:

        verify_full_system_dry_run.py
        verify_orchestration_extraction.py
        verify_paper_state_extraction.py
        verify_project_stage.py

    Each one isolates its runtime state correctly (STOCK_BOT_STATE_DIR ->
    mkdtemp, and later os.chdir into a mkdtemp), but it calls

        entry_barrier.bootstrap({"pending_orders": {}})

    at IMPORT time - before the os.chdir isolation takes effect. bootstrap()
    journals through state.journal.append_execution_journal, whose
    EXECUTION_LOG_FILE is a CWD-relative module constant, so the row landed in
    the real repo CSV.

    The fix redirects state.journal.EXECUTION_LOG_FILE (and, defensively,
    state.paper_state.PAPER_TRADE_STATE_FILE) into that verifier's own temp
    state dir for the duration of the bootstrap call ONLY, then restores both.
    Restoring matters: verify_paper_state_extraction.py check 6c reads
    EXECUTION_LOG_FILE afterwards and must still see the value it saw before,
    so no assertion is weakened or changed.

WHAT THIS FILE GUARDS
    Running the verifiers must leave every protected artifact byte-identical.
    The comparison catches creation, deletion, replacement, append, truncation
    and in-place byte rewrite - including a rewrite that preserves the length.
"""

from __future__ import annotations

import hashlib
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


PROTECTED_ARTIFACTS = (
    "paper_trade_state_stock_1h.json",
    "execution_journal_stock_1h_v1.csv",
    "closed_trades.csv",
    "strategy_config.json",
    "bot_config.py",
    # Phase 1A prospective telemetry, including the currently-missing case:
    # a verifier that CREATED this file would be reported as a change.
    "execution_telemetry_stock_1h_v1.jsonl",
)

FORMERLY_LEAKING_VERIFIERS = (
    "verify_full_system_dry_run.py",
    "verify_orchestration_extraction.py",
    "verify_paper_state_extraction.py",
    "verify_project_stage.py",
)

# The pre-existing, documented verifier failure. Everything else must pass.
KNOWN_FAILING_VERIFIER = "verify_r_coverage.py"


def fingerprint(path):
    """(exists, size, sha256). A missing file is a distinct, detectable state."""
    p = Path(path)
    if not p.is_file():
        return (False, None, None)
    data = p.read_bytes()
    return (True, len(data), hashlib.sha256(data).hexdigest())


def snapshot(root=ROOT, names=PROTECTED_ARTIFACTS):
    return {name: fingerprint(Path(root) / name) for name in names}


def classify(before, after):
    """Name the exact mutation mode, so a regression reports what happened."""
    changes = []
    for name in sorted(set(before) | set(after)):
        b = before.get(name, (False, None, None))
        a = after.get(name, (False, None, None))
        if b == a:
            continue
        if not b[0] and a[0]:
            changes.append("%s: CREATED (was absent)" % name)
        elif b[0] and not a[0]:
            changes.append("%s: DELETED" % name)
        elif a[1] > b[1]:
            changes.append("%s: APPENDED/GREW %s -> %s bytes" % (name, b[1], a[1]))
        elif a[1] < b[1]:
            changes.append("%s: TRUNCATED %s -> %s bytes" % (name, b[1], a[1]))
        else:
            changes.append(
                "%s: REWRITTEN in place, same %s bytes, sha256 %s -> %s"
                % (name, a[1], b[2][:12], a[2][:12]))
    return changes


def run_verifier(name, timeout=300):
    return subprocess.run([sys.executable, str(ROOT / name)], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=timeout)


def all_verifiers():
    return sorted(p.name for p in ROOT.glob("verify_*.py") if p.is_file())


# =========================================================================
# 1. the core guard
# =========================================================================
def test_formerly_leaking_verifiers_touch_no_protected_artifact():
    for name in FORMERLY_LEAKING_VERIFIERS:
        before = snapshot()
        completed = run_verifier(name)
        changes = classify(before, snapshot())
        assert_true(not changes,
                    "%s mutated protected artifacts:\n  %s"
                    % (name, "\n  ".join(changes)))
        assert_true(completed.returncode == 0,
                    "%s must still pass:\n%s\n%s"
                    % (name, completed.stdout[-3000:], completed.stderr[-1500:]))


def test_every_verifier_leaves_protected_artifacts_byte_identical():
    """The whole suite, one verifier at a time so a regression names itself."""
    # Skip inside a guard-spawned child run: 49 verifier subprocesses nested
    # inside another full-suite run is quadratic. The outer run covers it.
    if os.environ.get("STOCK_BOT_ARTIFACT_GUARD_CHILD") == "1":
        if pytest is not None:
            pytest.skip("nested guard child: the outer run already covers this")
        return
    names = all_verifiers()
    assert_true(names, "no verify_*.py scripts were found")

    offenders, failures = [], []
    for name in names:
        before = snapshot()
        completed = run_verifier(name)
        changes = classify(before, snapshot())
        if changes:
            offenders.append("%s -> %s" % (name, "; ".join(changes)))
        if completed.returncode != 0 and name != KNOWN_FAILING_VERIFIER:
            failures.append("%s (exit %s)" % (name, completed.returncode))

    assert_true(not offenders,
                "verifiers mutated protected artifacts:\n  "
                + "\n  ".join(offenders))
    assert_true(not failures,
                "unexpected verifier failures (only %s may fail):\n  %s"
                % (KNOWN_FAILING_VERIFIER, "\n  ".join(failures)))


def test_known_failing_verifier_is_still_the_only_expected_failure():
    """Pins the documented baseline: verify_r_coverage.py is the lone failure.

    Its cause is the pre-existing closed_trades.csv row-count mismatch, which
    is a data decision, not a code defect.
    """
    completed = run_verifier(KNOWN_FAILING_VERIFIER)
    assert_true(completed.returncode != 0,
                "%s now PASSES - the documented baseline changed; update this "
                "guard deliberately rather than by accident" % KNOWN_FAILING_VERIFIER)
    before = snapshot()
    run_verifier(KNOWN_FAILING_VERIFIER)
    assert_true(not classify(before, snapshot()),
                "even the failing verifier must not mutate protected artifacts")


# =========================================================================
# 2. the detector must catch every mutation mode
# =========================================================================
def _probe(tmp_path, name, mutate):
    target = tmp_path / name
    target.write_text("seed-content\n", encoding="utf-8")
    before = snapshot(tmp_path, (name,))
    mutate(target)
    return classify(before, snapshot(tmp_path, (name,)))


def test_detects_creation(tmp_path):
    name = "paper_trade_state_stock_1h.json"
    before = snapshot(tmp_path, (name,))
    assert_true(before[name] == (False, None, None), "must start absent")
    (tmp_path / name).write_text("{}", encoding="utf-8")
    changes = classify(before, snapshot(tmp_path, (name,)))
    assert_true(changes and "CREATED" in changes[0], repr(changes))


def test_detects_deletion(tmp_path):
    changes = _probe(tmp_path, "bot_config.py", lambda p: p.unlink())
    assert_true(changes and "DELETED" in changes[0], repr(changes))


def test_detects_append(tmp_path):
    changes = _probe(tmp_path, "execution_journal_stock_1h_v1.csv",
                     lambda p: p.write_text(p.read_text(encoding="utf-8")
                                            + "extra,row\n", encoding="utf-8"))
    assert_true(changes and "APPENDED/GREW" in changes[0], repr(changes))


def test_detects_truncation(tmp_path):
    changes = _probe(tmp_path, "closed_trades.csv",
                     lambda p: p.write_text("s\n", encoding="utf-8"))
    assert_true(changes and "TRUNCATED" in changes[0], repr(changes))


def test_detects_in_place_byte_rewrite_of_equal_length(tmp_path):
    """The subtle one: identical size, different bytes."""
    changes = _probe(tmp_path, "strategy_config.json",
                     lambda p: p.write_text("SEED-CONTENT\n", encoding="utf-8"))
    assert_true(changes and "REWRITTEN in place" in changes[0], repr(changes))


def test_detects_replacement_via_atomic_rename(tmp_path):
    """os.replace is how the engine publishes state - it must be caught too."""
    name = "paper_trade_state_stock_1h.json"
    target = tmp_path / name
    target.write_text('{"pending_orders": {}}', encoding="utf-8")
    before = snapshot(tmp_path, (name,))
    staged = tmp_path / (name + ".tmp")
    staged.write_text('{"pending_orders": {"AAPL": 1}}', encoding="utf-8")
    os.replace(staged, target)
    changes = classify(before, snapshot(tmp_path, (name,)))
    assert_true(changes, "an atomic replace must be detected: %r" % (changes,))


def test_guard_covers_every_required_artifact():
    for required in ("paper_trade_state_stock_1h.json",
                     "execution_journal_stock_1h_v1.csv", "closed_trades.csv",
                     "strategy_config.json", "bot_config.py"):
        assert_true(required in PROTECTED_ARTIFACTS,
                    "%s must be protected" % required)


# =========================================================================
# 3. the isolation seam in the verifiers themselves
# =========================================================================
def test_every_import_time_bootstrap_redirects_the_journal():
    """Any verifier that bootstraps at import must redirect the journal first.

    The bootstrap runs before the verifier's own os.chdir isolation, so the
    redirect is the only thing standing between it and the production CSV.
    """
    for name in all_verifiers():
        source = (ROOT / name).read_text(encoding="utf-8")
        if "entry_barrier" not in source or ".bootstrap(" not in source:
            continue
        bootstrap_at = source.index(".bootstrap(")
        prelude = source[:bootstrap_at]
        assert_true("EXECUTION_LOG_FILE" in prelude,
                    "%s calls bootstrap() without first redirecting "
                    "state.journal.EXECUTION_LOG_FILE" % name)


def test_the_redirect_is_restored_after_bootstrap():
    """Restoring is what keeps later assertions seeing the original value."""
    for name in FORMERLY_LEAKING_VERIFIERS:
        source = (ROOT / name).read_text(encoding="utf-8")
        assert_true("_saved_journal" in source and "finally:" in source,
                    "%s must restore EXECUTION_LOG_FILE in a finally block"
                    % name)


def test_verifier_isolation_did_not_touch_production_engine_modules():
    """The fix is verifier-side only: no engine module may IMPORT a verifier.

    Checked against import statements, not raw substrings - state/paper_state.py
    legitimately names verify_project_stage.py in its module docstring, and a
    prose mention is not a dependency.
    """
    for module in ("state/journal.py", "state/paper_state.py",
                   "state/entry_barrier.py"):
        source = (ROOT / module).read_text(encoding="utf-8")
        for lineno, line in enumerate(source.splitlines(), 1):
            stripped = line.strip()
            if not (stripped.startswith("import ")
                    or stripped.startswith("from ")):
                continue
            assert_true("verify_" not in stripped,
                        "%s:%d imports a verifier: %s"
                        % (module, lineno, stripped))
