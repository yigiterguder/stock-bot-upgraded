"""Schema-migration tests for the two append-only CSV schemas.

Both schemas grew by exactly one trailing column when the strategy epoch was
introduced:

    execution journal    39 -> 40   (state.journal._EXECUTION_JOURNAL_FIELDS)
    closed_trades.csv    28 -> 29   (export_closed_trades.FIELDS)

The migrations were previously verified only as static prefix relationships;
nothing exercised the actual rewrite. These tests drive the REAL migration
functions against fixtures built in tmp_path.

SAFETY: every path here is a pytest tmp_path. No test reads or writes the
production execution journal, closed_trades.csv, paper state, telemetry file,
or any report. The production files migrate naturally on the next real bot run
or export, which is deliberately NOT triggered here.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import export_closed_trades as exporter                # noqa: E402
from state import journal as journal_mod               # noqa: E402

try:
    import pytest
except ImportError:                                    # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


JOURNAL_FIELDS = list(journal_mod._EXECUTION_JOURNAL_FIELDS)
CLOSED_FIELDS = list(exporter.FIELDS)
NEW_COLUMN = "strategy_epoch_id"


def _read(path):
    with open(path, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    return rows[0], rows[1:]


def _write(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


# =========================================================================
# shared schema facts
# =========================================================================
def test_journal_schema_grew_by_one_trailing_column():
    assert_true(len(JOURNAL_FIELDS) == 40, f"expected 40, got {len(JOURNAL_FIELDS)}")
    assert_true(JOURNAL_FIELDS[-1] == NEW_COLUMN,
                f"{NEW_COLUMN} must be LAST: {JOURNAL_FIELDS[-3:]}")


def test_closed_trades_schema_grew_by_one_trailing_column():
    assert_true(len(CLOSED_FIELDS) == 29, f"expected 29, got {len(CLOSED_FIELDS)}")
    assert_true(CLOSED_FIELDS[-1] == NEW_COLUMN,
                f"{NEW_COLUMN} must be LAST: {CLOSED_FIELDS[-3:]}")


# =========================================================================
# journal 39 -> 40
# =========================================================================
def _journal_fixture(tmp_path, n_rows=3):
    """A 39-column journal with distinguishable cell values in every column."""
    old = JOURNAL_FIELDS[:-1]
    assert_true(len(old) == 39, f"fixture must be 39 columns, got {len(old)}")
    rows = [[f"r{i}c{j}" for j in range(len(old))] for i in range(n_rows)]
    path = tmp_path / "execution_journal_test.csv"
    _write(path, old, rows)
    return path, old, rows


def test_journal_migration_39_to_40(tmp_path):
    path, old_header, old_rows = _journal_fixture(tmp_path)

    journal_mod._migrate_execution_journal_if_needed(str(path), JOURNAL_FIELDS)
    header, rows = _read(path)

    assert_true(header == JOURNAL_FIELDS, f"header not migrated: {header[-3:]}")
    assert_true(len(header) == 40, f"expected 40 columns, got {len(header)}")
    assert_true(len(rows) == len(old_rows),
                f"row count changed: {len(old_rows)} -> {len(rows)}")
    for i, (before, after) in enumerate(zip(old_rows, rows)):
        assert_true(after[:39] == before,
                    f"row {i} pre-existing cells changed:\n{before}\n{after}")
        assert_true(after[39] == "",
                    f"row {i} must be blank-padded, got {after[39]!r}")
        assert_true(len(after) == 40, f"row {i} has {len(after)} cells")


def test_journal_migration_leaves_historical_epoch_blank(tmp_path):
    path, _, _ = _journal_fixture(tmp_path)
    journal_mod._migrate_execution_journal_if_needed(str(path), JOURNAL_FIELDS)
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
    assert_true(all(r[NEW_COLUMN] == "" for r in rows),
                "no historical journal row may claim an epoch")


def test_journal_new_row_aligns_after_migration(tmp_path, monkeypatch):
    path, _, old_rows = _journal_fixture(tmp_path)
    monkeypatch.setattr(journal_mod, "EXECUTION_LOG_FILE", str(path))
    monkeypatch.setattr(journal_mod, "_JOURNAL_MIGRATION_DONE", False)

    journal_mod.append_execution_journal(
        "ORDER_SUBMITTED", "NVDA", direction="BUY", status="submitted",
        client_order_id="coid-new", strategy_epoch_id="A_PLUS_B_PAPER_V1")

    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
    assert_true(len(rows) == len(old_rows) + 1, f"expected one new row: {len(rows)}")
    new = rows[-1]
    assert_true(new["event_type"] == "ORDER_SUBMITTED", repr(new["event_type"]))
    assert_true(new["symbol"] == "NVDA", repr(new["symbol"]))
    assert_true(new["client_order_id"] == "coid-new", repr(new["client_order_id"]))
    assert_true(new[NEW_COLUMN] == "A_PLUS_B_PAPER_V1",
                f"the new column must align: {new[NEW_COLUMN]!r}")
    assert_true(all(r[NEW_COLUMN] == "" for r in rows[:-1]),
                "the migration must not back-fill historical rows")


def test_journal_migration_is_idempotent(tmp_path):
    path, _, _ = _journal_fixture(tmp_path)
    journal_mod._migrate_execution_journal_if_needed(str(path), JOURNAL_FIELDS)
    first = path.read_bytes()
    journal_mod._migrate_execution_journal_if_needed(str(path), JOURNAL_FIELDS)
    assert_true(path.read_bytes() == first,
                "a second migration must be a byte-identical no-op")


def test_journal_non_prefix_header_is_left_alone(tmp_path, capsys):
    path = tmp_path / "journal_foreign.csv"
    foreign = ["totally", "unrelated", "columns"]
    rows = [["a", "b", "c"], ["d", "e", "f"]]
    _write(path, foreign, rows)
    before = path.read_bytes()

    journal_mod._migrate_execution_journal_if_needed(str(path), JOURNAL_FIELDS)

    assert_true(path.read_bytes() == before,
                "a non-prefix header must leave the file byte-identical")
    assert_true("[JOURNAL MIGRATE WARN]" in capsys.readouterr().out,
                "the refusal must be reported")


def test_journal_reordered_header_is_refused(tmp_path):
    """Reordering is not an append-only growth and must be refused."""
    path = tmp_path / "journal_reordered.csv"
    reordered = list(JOURNAL_FIELDS[:39])
    reordered[0], reordered[1] = reordered[1], reordered[0]
    _write(path, reordered, [["x"] * 39])
    before = path.read_bytes()
    journal_mod._migrate_execution_journal_if_needed(str(path), JOURNAL_FIELDS)
    assert_true(path.read_bytes() == before, "a reordered header must be refused")


def test_journal_migration_no_op_on_missing_and_empty_files(tmp_path):
    missing = tmp_path / "does_not_exist.csv"
    journal_mod._migrate_execution_journal_if_needed(str(missing), JOURNAL_FIELDS)
    assert_true(not missing.exists(), "a missing file must not be created")

    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    journal_mod._migrate_execution_journal_if_needed(str(empty), JOURNAL_FIELDS)
    assert_true(empty.read_text(encoding="utf-8") == "",
                "an empty file must be left alone")


# =========================================================================
# closed trades 28 -> 29
# =========================================================================
def _closed_fixture(tmp_path, n_rows=3):
    """A 28-column closed_trades.csv with a usable dedup key per row."""
    old = CLOSED_FIELDS[:-1]
    assert_true(len(old) == 28, f"fixture must be 28 columns, got {len(old)}")
    coid = old.index("client_order_id")
    rows = []
    for i in range(n_rows):
        row = [f"r{i}c{j}" for j in range(len(old))]
        row[coid] = f"coid-{i}"
        rows.append(row)
    path = tmp_path / "closed_trades.csv"
    _write(path, old, rows)
    return path, old, rows


def test_closed_trades_migration_28_to_29(tmp_path):
    path, _, old_rows = _closed_fixture(tmp_path)

    exporter._migrate_schema_if_needed(str(path))
    header, rows = _read(path)

    assert_true(header == CLOSED_FIELDS, f"header not migrated: {header[-3:]}")
    assert_true(len(header) == 29, f"expected 29 columns, got {len(header)}")
    assert_true(len(rows) == len(old_rows),
                f"row count changed: {len(old_rows)} -> {len(rows)}")
    for i, (before, after) in enumerate(zip(old_rows, rows)):
        assert_true(after[:28] == before,
                    f"row {i} pre-existing cells changed:\n{before}\n{after}")
        assert_true(after[28] == "",
                    f"row {i} must be blank-padded, got {after[28]!r}")
        assert_true(len(after) == 29, f"row {i} has {len(after)} cells")


def test_closed_trades_migration_leaves_historical_epoch_blank(tmp_path):
    path, _, _ = _closed_fixture(tmp_path)
    exporter._migrate_schema_if_needed(str(path))
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
    assert_true(all(r[NEW_COLUMN] == "" for r in rows),
                "no historical closed trade may claim an epoch")


def test_closed_trades_dedup_keys_survive_migration(tmp_path):
    path, _, _ = _closed_fixture(tmp_path)
    before = exporter._read_existing_keys(str(path))
    exporter._migrate_schema_if_needed(str(path))
    after = exporter._read_existing_keys(str(path))
    assert_true(before == after,
                f"dedup keys changed across migration: {before} -> {after}")
    assert_true(before == {"coid-0", "coid-1", "coid-2"}, repr(before))


def test_closed_trades_new_row_aligns_after_migration(tmp_path):
    path, _, old_rows = _closed_fixture(tmp_path)
    exporter._migrate_schema_if_needed(str(path))

    new_row = {f: "" for f in CLOSED_FIELDS}
    new_row.update({
        "opened_at": "2026-08-07T00:00:00+00:00",
        "closed_at": "2026-08-07T01:00:00+00:00",
        "symbol": "NVDA", "direction": "BUY", "setup_rank": "A",
        "client_order_id": "coid-new", "strategy_epoch_id": "A_PLUS_B_PAPER_V1",
    })
    exporter._append_rows(str(path), [new_row])

    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
    assert_true(len(rows) == len(old_rows) + 1, f"expected one new row: {len(rows)}")
    assert_true(rows[-1]["symbol"] == "NVDA", repr(rows[-1]["symbol"]))
    assert_true(rows[-1][NEW_COLUMN] == "A_PLUS_B_PAPER_V1",
                f"the new column must align: {rows[-1][NEW_COLUMN]!r}")
    assert_true(all(r[NEW_COLUMN] == "" for r in rows[:-1]),
                "the migration must not back-fill historical rows")
    assert_true(exporter._read_existing_keys(str(path)) ==
                {"coid-0", "coid-1", "coid-2", "coid-new"},
                "dedup must see the appended row")


def test_closed_trades_migration_is_idempotent(tmp_path):
    path, _, _ = _closed_fixture(tmp_path)
    exporter._migrate_schema_if_needed(str(path))
    first = path.read_bytes()
    exporter._migrate_schema_if_needed(str(path))
    assert_true(path.read_bytes() == first,
                "a second migration must be a byte-identical no-op")


def test_closed_trades_non_prefix_header_raises_system_exit(tmp_path):
    path = tmp_path / "closed_trades_foreign.csv"
    _write(path, ["totally", "unrelated", "columns"], [["a", "b", "c"]])
    before = path.read_bytes()

    raised = False
    try:
        exporter._migrate_schema_if_needed(str(path))
    except SystemExit:
        raised = True
    assert_true(raised, "an unrecognized header must raise SystemExit")
    assert_true(path.read_bytes() == before,
                "the refused file must be left byte-identical")


def test_closed_trades_reordered_header_raises_system_exit(tmp_path):
    path = tmp_path / "closed_trades_reordered.csv"
    reordered = list(CLOSED_FIELDS[:28])
    reordered[0], reordered[1] = reordered[1], reordered[0]
    _write(path, reordered, [["x"] * 28])

    raised = False
    try:
        exporter._migrate_schema_if_needed(str(path))
    except SystemExit:
        raised = True
    assert_true(raised, "a reordered header must raise SystemExit")


def test_closed_trades_migration_no_op_on_missing_and_empty_files(tmp_path):
    missing = tmp_path / "does_not_exist.csv"
    exporter._migrate_schema_if_needed(str(missing))
    assert_true(not missing.exists(), "a missing file must not be created")

    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    exporter._migrate_schema_if_needed(str(empty))
    assert_true(empty.read_text(encoding="utf-8") == "",
                "an empty file must be left alone")


# =========================================================================
# production files stay UNMIGRATED (these tests must never trigger it)
# =========================================================================
def test_production_files_are_still_unmigrated_prefixes():
    """Confirms the real files are untouched and migration is still pending."""
    for rel, schema in ((f"execution_journal_stock_1h_v1.csv", JOURNAL_FIELDS),
                        ("closed_trades.csv", CLOSED_FIELDS)):
        path = ROOT / rel
        if not path.is_file():                        # pragma: no cover
            continue
        with open(path, "r", newline="", encoding="utf-8") as f:
            header = next(csv.reader(f))
        assert_true(header == schema[:len(header)],
                    f"{rel} header must remain a strict prefix of the schema")
        assert_true(len(header) == len(schema) - 1,
                    f"{rel} must still be one column behind (unmigrated): "
                    f"{len(header)} vs {len(schema)}")
