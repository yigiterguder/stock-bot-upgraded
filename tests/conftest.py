"""Session-wide guard: tests must never disturb production runtime artifacts.

The original invariant for production telemetry was "the file must be ABSENT".
That held only while no real entry had ever been made. The first authorized
paper entry legitimately created
``execution_telemetry_stock_1h_v1.jsonl``, at which point an absence assertion
started failing for a correct system - and, worse, would have pressured someone
into deleting real trading evidence to make a test pass.

The correct invariant is STATE-RELATIVE and strictly stronger:

    whatever the production artifacts looked like when the session started,
    they must look byte-identical when it ends.

That catches everything absence caught (creating a previously-absent file is a
change) while also catching truncation, appending, rewriting and deletion of a
file that legitimately exists. Nothing here ever deletes, repairs or rewrites a
production artifact - it only observes.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent

# Production artifacts no test may create, delete, truncate, append to or
# rewrite. Mirrors tests/test_runtime_artifact_isolation.PROTECTED_ARTIFACTS.
PROTECTED_ARTIFACTS = (
    "paper_trade_state_stock_1h.json",
    "closed_trades.csv",
    "strategy_config.json",
    "bot_config.py",
    "execution_journal_stock_1h_v1.csv",
    "execution_telemetry_stock_1h_v1.jsonl",
)

PRODUCTION_TELEMETRY = "execution_telemetry_stock_1h_v1.jsonl"
TELEMETRY_LOCK_SUFFIX = ".lock"


def fingerprint(path):
    """(exists, size, sha256). A missing file is a DISTINCT state, not an error."""
    p = Path(path)
    if not p.is_file():
        return (False, None, None)
    data = p.read_bytes()
    return (True, len(data), hashlib.sha256(data).hexdigest())


def snapshot_protected(root=ROOT, names=PROTECTED_ARTIFACTS):
    return {name: fingerprint(Path(root) / name) for name in names}


def describe_changes(before, after):
    """Human-readable diff. Empty list means byte-identical."""
    changes = []
    for name in sorted(set(before) | set(after)):
        b = before.get(name, (False, None, None))
        a = after.get(name, (False, None, None))
        if b == a:
            continue
        if not b[0] and a[0]:
            changes.append("%s: CREATED (was absent)" % name)
        elif b[0] and not a[0]:
            changes.append("%s: DELETED (existed at session start)" % name)
        elif b[1] == a[1]:
            changes.append("%s: REWRITTEN in place, same length %s (%s -> %s)"
                           % (name, a[1], (b[2] or "-")[:12], (a[2] or "-")[:12]))
        else:
            changes.append("%s: MODIFIED size %s -> %s (%s -> %s)"
                           % (name, b[1], a[1],
                              (b[2] or "-")[:12], (a[2] or "-")[:12]))
    return changes


# Captured when conftest is imported - i.e. before any test runs - so it is a
# true session-start baseline for both the outer run and any nested child run.
SESSION_START_PROTECTED = snapshot_protected()


@pytest.fixture(scope="session")
def protected_baseline():
    """Session-start fingerprints of every protected production artifact."""
    return dict(SESSION_START_PROTECTED)


@pytest.fixture(scope="session")
def production_telemetry_baseline():
    """(path, session-start fingerprint) for the production telemetry log."""
    return (str(ROOT / PRODUCTION_TELEMETRY),
            SESSION_START_PROTECTED[PRODUCTION_TELEMETRY])


@pytest.fixture(scope="session", autouse=True)
def _protected_artifacts_unchanged_across_the_session():
    """Fail the session if any protected artifact changed while tests ran."""
    yield
    changes = describe_changes(SESSION_START_PROTECTED, snapshot_protected())
    if changes:
        raise AssertionError(
            "the test session modified protected production artifacts:\n  "
            + "\n  ".join(changes))
