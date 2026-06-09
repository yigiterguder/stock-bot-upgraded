"""Verify the execution-journal APPEND-row schema contract.

Sibling to verify_journal_extraction.py (which proves the extraction was
behavior-preserving). This script narrows in on the one invariant every
downstream reader (export_closed_trades.py, the analyzer) leans on:

  *Every row append_execution_journal writes conforms to the schema, no
   matter which kwargs the caller passed.*

Concretely it proves, without touching the live journal:
  - the schema itself is structurally sound (no duplicate columns, all str,
    non-empty) -- a duplicate fieldname would make DictWriter/DictReader
    silently collide columns
  - a fresh file gets exactly ONE header line, equal to the schema in order
  - a second append does NOT re-emit the header (append, not rewrite)
  - EVERY appended row is exactly len(SCHEMA) wide and keyed by SCHEMA,
    whether the caller passed a sparse or a full kwarg set
  - mandatory columns (timestamp, strategy_version, event_type, symbol)
    auto-populate even when omitted by the caller
  - falsy-but-real values (qty=0, entry=0.0) are PRESERVED, not dropped
  - None / "" for a known field becomes a blank cell, never the literal
    "None" string (the analyzer would mis-bucket that)
  - unknown/extra kwargs are silently ignored -- they neither add a column
    nor raise (extrasaction="ignore")
  - a write failure never raises (logging must never break trading)

Run:  python verify_journal_append_schema.py    (exit 0 = all pass)
"""
import csv
import os
import sys
import tempfile

import stock_bot_1h as b
from state import journal as j

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


SCHEMA = b._EXECUTION_JOURNAL_FIELDS


def _rows(path):
    return list(csv.reader(open(path, encoding="utf-8")))


def _drows(path):
    return list(csv.DictReader(open(path, encoding="utf-8")))


# 1) schema structural integrity (pure invariants, no I/O)
record("1a. schema is non-empty", len(SCHEMA) > 0, f"ncols={len(SCHEMA)}")
record("1b. schema has no duplicate column names",
       len(SCHEMA) == len(set(SCHEMA)),
       f"unique={len(set(SCHEMA))}/{len(SCHEMA)}")
record("1c. every schema column is a non-empty str",
       all(isinstance(c, str) and c for c in SCHEMA))
for _mandatory in ("timestamp", "strategy_version", "event_type", "symbol"):
    record(f"1d. mandatory column '{_mandatory}' present in schema",
           _mandatory in SCHEMA)

_cwd = os.getcwd()
_saved_log = j.EXECUTION_LOG_FILE
_saved_done = j._JOURNAL_MIGRATION_DONE
_tmp = tempfile.mkdtemp()
os.chdir(_tmp)
try:
    j._JOURNAL_MIGRATION_DONE = False  # force the one-time migration check

    # 2) fresh file -> exactly one header line == schema (in order)
    b.append_execution_journal(
        "ORDER_SUBMITTED", "AAPL", direction="BUY", qty=10, entry=100.0,
        sl=98.0, tp=104.0, setup_rank="A", atr_regime="normal",
        session_bucket="mid", data_source="alpaca",
    )
    rows = _rows(b.EXECUTION_LOG_FILE)
    record("2a. fresh file: first line == schema (same fields & order)",
           rows[0] == SCHEMA)
    record("2b. fresh file: exactly one header line",
           sum(1 for r in rows if r == SCHEMA) == 1)
    record("2c. fresh file: one header + one data row", len(rows) == 2)

    # 3) second append (sparse kwargs) does NOT re-emit the header
    b.append_execution_journal("PENDING_QUEUED", "MSFT")
    rows = _rows(b.EXECUTION_LOG_FILE)
    record("3a. second append: header still appears exactly once",
           sum(1 for r in rows if r == SCHEMA) == 1)
    record("3b. second append: now one header + two data rows",
           len(rows) == 3)

    # 4) EVERY row is exactly schema-wide and schema-keyed, regardless of
    #    how many kwargs the caller supplied (full row vs sparse row)
    drows = _drows(b.EXECUTION_LOG_FILE)
    record("4a. every appended row keyed exactly by schema",
           all(list(d.keys()) == SCHEMA for d in drows))
    record("4b. every appended row is exactly len(SCHEMA) wide",
           all(len(d) == len(SCHEMA) for d in drows),
           f"widths={[len(d) for d in drows]}")
    # raw column count too (DictReader can mask ragged rows; check rows[])
    record("4c. raw data rows all have len(SCHEMA) columns",
           all(len(r) == len(SCHEMA) for r in rows[1:]))

    full, sparse = drows[0], drows[1]

    # 5) mandatory columns auto-populate even on the sparse caller
    record("5a. sparse row: timestamp auto-populated",
           sparse["timestamp"] != "" and "T" in sparse["timestamp"])
    record("5b. sparse row: strategy_version == STRATEGY_VERSION",
           sparse["strategy_version"] == b.STRATEGY_VERSION)
    record("5c. sparse row: event_type & symbol land",
           sparse["event_type"] == "PENDING_QUEUED" and sparse["symbol"] == "MSFT")

    # 6) falsy-but-real values are preserved (0 / 0.0 must NOT be dropped)
    b.append_execution_journal("ZERO_TEST", "ZRO", qty=0, entry=0.0, risk_pct=0)
    z = _drows(b.EXECUTION_LOG_FILE)[-1]
    record("6a. qty=0 preserved (not dropped to blank)", z["qty"] == "0")
    record("6b. entry=0.0 preserved (not dropped to blank)",
           z["entry"] in ("0.0", "0"))
    record("6c. risk_pct=0 preserved (not dropped to blank)", z["risk_pct"] == "0")

    # 7) None / "" for a known field -> blank cell, never the literal "None"
    b.append_execution_journal("NONE_TEST", "NUL", entry=None, sl="", tp=105.0)
    n = _drows(b.EXECUTION_LOG_FILE)[-1]
    record("7a. entry=None -> blank cell (not 'None')", n["entry"] == "")
    record("7b. sl='' -> blank cell", n["sl"] == "")
    record("7c. a real neighbour value still lands (tp=105.0)", n["tp"] == "105.0")
    record("7d. no cell anywhere is the literal 'None'",
           all(all(v != "None" for v in d.values()) for d in _drows(b.EXECUTION_LOG_FILE)))

    # 8) unknown/extra kwargs are ignored: no new column, no raise, row stays wide
    pre_cols = len(_rows(b.EXECUTION_LOG_FILE)[0])
    raised = False
    try:
        b.append_execution_journal(
            "EXTRA_TEST", "XTR", qty=1,
            not_a_real_column="boom", another_bogus=123,
        )
    except Exception:
        raised = True
    post = _rows(b.EXECUTION_LOG_FILE)
    record("8a. extra kwargs do not raise", not raised)
    record("8b. extra kwargs do not widen the header", len(post[0]) == pre_cols)
    record("8c. extra-kwarg row is still exactly len(SCHEMA) wide",
           len(post[-1]) == len(SCHEMA))
    record("8d. bogus keys did not become columns",
           "not_a_real_column" not in post[0] and "another_bogus" not in post[0])

    # 9) write failure never raises (logging must never break trading).
    #    Point the log at a path whose parent is a *file*, so open('a') fails.
    blocker = os.path.join(_tmp, "blocker")
    with open(blocker, "w", encoding="utf-8") as f:
        f.write("x")
    j.EXECUTION_LOG_FILE = os.path.join(blocker, "cannot", "journal.csv")
    raised = False
    rv = "sentinel"
    try:
        rv = b.append_execution_journal("FAIL_TEST", "ERR", qty=1)
    except Exception:
        raised = True
    record("9a. append swallows write failure (no raise)", not raised)
    record("9b. append returns None on write failure", rv is None)
finally:
    os.chdir(_cwd)
    j.EXECUTION_LOG_FILE = _saved_log
    j._JOURNAL_MIGRATION_DONE = _saved_done

print("\n=== journal append-schema contract verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
