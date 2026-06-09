"""closed_trades.csv schema-migration + dedup regression coverage (audit-only).

Drives the append-only CSV plumbing of export_closed_trades.py with SYNTHETIC
fixtures in a throwaway temp dir (no SDK, no network, no credentials, no writes
to the real closed_trades.csv) and pins the history-preservation contract:

  * additive schema migration NEVER rewrites legacy cell values — it only
    appends blank columns, so historical rows survive verbatim;
  * an up-to-date header is a no-op (byte-identical file);
  * an unrecognized header is REFUSED (fail-closed SystemExit) rather than
    risk corrupting an unrelated CSV;
  * dedup keys are read from client_order_id (falling back to entry_order_id);
  * appending refuses a header that doesn't match the writer's schema.

Design principle (matches the codebase + the operator's rule): closed_trades.csv
is append-only history. Adding a field must blank-pad old rows, never backfill or
mutate them. This verifier locks that behavior so a migration regression can't
silently rewrite trade history.

Covers:
  1. Legacy prefix-header file migrates: header becomes the full schema, every
     legacy cell is preserved verbatim, new columns are blank, row count + order
     unchanged.
  2. Current-schema header is a no-op (file bytes unchanged).
  3. Empty file (header-only or truly empty) migrates/handles without error.
  4. Unrelated (non-prefix) header is REFUSED with SystemExit; file untouched.
  5. _read_existing_keys returns client_order_id, falling back to entry_order_id,
     skipping blank keys.
  6. _append_rows on a new file writes the header + projected rows.
  7. _append_rows appends to an existing current-schema file (history kept).
  8. _append_rows refuses a file whose header isn't the writer's schema.
  9. The audit pulls in no alpaca-py / broker SDK and writes no repo-local files.

Run:  python verify_closed_trades_schema.py     (exit 0 = all pass)
"""
from __future__ import annotations

import csv
import hashlib
import os
import sys
import tempfile

import export_closed_trades as ex


results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def _emit_and_exit():
    print("\n=== closed_trades.csv schema-migration + dedup regression coverage ===")
    all_ok = True
    for name, ok, detail in results:
        all_ok = all_ok and ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
    print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
    sys.exit(0 if all_ok else 1)


def _sha(path):
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            w.writerow(r)


def _read_csv(path):
    with open(path, "r", newline="", encoding="utf-8") as f:
        rdr = csv.reader(f)
        return list(rdr)


def _raises_systemexit(fn, *a, **k):
    try:
        fn(*a, **k)
        return False
    except SystemExit:
        return True


FIELDS = ex.FIELDS
_repo = os.path.dirname(os.path.abspath(__file__))
_repo_listing_before = set(os.listdir(_repo))
_tmp = tempfile.mkdtemp(prefix="cts_schema_")

# ===== 1. legacy prefix-header migrates, preserving history verbatim =======
# The original schema was the first 15 columns (before entry_order_id /
# exit_order_id / r_multiple and the Stage 4A metadata block were added).
LEGACY_HEADER = FIELDS[:15]
legacy_rows = [
    ["2026-01-01T14:00:00+00:00", "2026-01-01T15:00:00+00:00", "AAPL", "BUY",
     "A", "10", "100.0", "104.0", "97.0", "104.0", "take_profit", "40.0",
     "2.0", "14", "coid-legacy-1"],
    ["2026-01-02T14:00:00+00:00", "2026-01-02T16:00:00+00:00", "MSFT", "SELL",
     "A", "5", "200.0", "203.0", "203.0", "194.0", "stop_loss", "-15.0",
     "2.0", "14", "coid-legacy-2"],
]
p1 = os.path.join(_tmp, "legacy.csv")
_write_csv(p1, LEGACY_HEADER, legacy_rows)
ex._migrate_schema_if_needed(p1)
migrated = _read_csv(p1)
record("1a. migrated header is the full current schema", migrated[0] == FIELDS)
record("1b. row count preserved (no row dropped/added)", len(migrated) - 1 == len(legacy_rows))
# Every legacy cell must survive verbatim in its original column position.
legacy_preserved = all(
    migrated[i + 1][: len(LEGACY_HEADER)] == legacy_rows[i]
    for i in range(len(legacy_rows))
)
record("1c. every legacy cell preserved verbatim (history not rewritten)", legacy_preserved)
# Newly added columns are blank for legacy rows (blank-pad, never backfilled).
pad = len(FIELDS) - len(LEGACY_HEADER)
new_cols_blank = all(
    migrated[i + 1][len(LEGACY_HEADER):] == [""] * pad
    for i in range(len(legacy_rows))
)
record("1d. new columns are blank-padded for legacy rows (no backfill)", new_cols_blank)
record("1e. row order preserved",
       [r[14] for r in migrated[1:]] == ["coid-legacy-1", "coid-legacy-2"])

# ===== 2. current-schema header is a no-op (bytes unchanged) ================
p2 = os.path.join(_tmp, "current.csv")
cur_row = {f: "" for f in FIELDS}
cur_row.update({"symbol": "NVDA", "client_order_id": "coid-cur", "exit_reason": "take_profit"})
ex._append_rows(p2, [cur_row])           # creates a fresh, current-schema file
sha_before = _sha(p2)
ex._migrate_schema_if_needed(p2)
record("2. up-to-date file is a no-op migration (byte-identical)",
       _sha(p2) == sha_before and sha_before is not None)

# ===== 3. empty / header-only files handled without error ==================
p3a = os.path.join(_tmp, "empty.csv")
open(p3a, "w", encoding="utf-8").close()  # truly empty
err_empty = False
try:
    ex._migrate_schema_if_needed(p3a)
except SystemExit:
    err_empty = True
record("3a. truly-empty file migrates without refusing", err_empty is False)
p3b = os.path.join(_tmp, "header_only.csv")
_write_csv(p3b, LEGACY_HEADER, [])
ex._migrate_schema_if_needed(p3b)
record("3b. header-only legacy file upgrades to full schema",
       _read_csv(p3b)[0] == FIELDS)

# ===== 4. unrelated header is REFUSED, file left untouched ==================
p4 = os.path.join(_tmp, "alien.csv")
alien_header = ["totally", "unrelated", "columns"]
_write_csv(p4, alien_header, [["1", "2", "3"]])
sha_alien = _sha(p4)
record("4a. non-prefix header refused with SystemExit (fail-closed)",
       _raises_systemexit(ex._migrate_schema_if_needed, p4))
record("4b. refused file is left byte-untouched", _sha(p4) == sha_alien)

# ===== 5. _read_existing_keys dedup-key extraction =========================
p5 = os.path.join(_tmp, "keys.csv")
row_a = {f: "" for f in FIELDS}
row_a["client_order_id"] = "coid-A"
row_b = {f: "" for f in FIELDS}                       # no coid -> fall back to entry id
row_b["entry_order_id"] = "entry-B"
row_c = {f: "" for f in FIELDS}                       # neither -> contributes no key
ex._append_rows(p5, [row_a, row_b, row_c])
keys = ex._read_existing_keys(p5)
record("5a. client_order_id used as dedup key", "coid-A" in keys)
record("5b. entry_order_id used when coid is blank", "entry-B" in keys)
record("5c. blank-key row contributes no dedup key", keys == {"coid-A", "entry-B"})
record("5d. missing file yields empty key set",
       ex._read_existing_keys(os.path.join(_tmp, "nope.csv")) == set())

# ===== 6. _append_rows writes header + projected rows on a new file =========
p6 = os.path.join(_tmp, "fresh.csv")
ex._append_rows(p6, [dict(cur_row, client_order_id="coid-fresh")])
fresh = _read_csv(p6)
record("6a. new append-file gets the full-schema header", fresh[0] == FIELDS)
record("6b. new append-file has exactly one data row", len(fresh) == 2)
record("6c. appended row carries its client_order_id",
       fresh[1][FIELDS.index("client_order_id")] == "coid-fresh")

# ===== 7. _append_rows appends to an existing current-schema file ==========
ex._append_rows(p6, [dict(cur_row, client_order_id="coid-fresh-2")])
fresh2 = _read_csv(p6)
record("7a. append preserves prior rows (history kept)",
       fresh2[1][FIELDS.index("client_order_id")] == "coid-fresh")
record("7b. append adds the new row", len(fresh2) == 3
       and fresh2[2][FIELDS.index("client_order_id")] == "coid-fresh-2")

# ===== 8. _append_rows refuses a mismatched-header file ====================
p8 = os.path.join(_tmp, "mismatch.csv")
_write_csv(p8, LEGACY_HEADER, [])     # old header; writer expects full FIELDS
record("8. append refuses a header that isn't the writer's schema",
       _raises_systemexit(ex._append_rows, p8, [cur_row]))

# ===== 9. no SDK pulled in, no repo files written ==========================
record("9a. schema audit uses no alpaca-py / broker SDK",
       "alpaca" not in sys.modules,
       "alpaca present in sys.modules" if "alpaca" in sys.modules else "")
_new = [f for f in (set(os.listdir(_repo)) - _repo_listing_before)
        if "__pycache__" not in f and not f.endswith(".pyc")]
record("9b. audit created no repo-local files (writes confined to temp dir)",
       not _new, f"new={_new}" if _new else "")

_emit_and_exit()
