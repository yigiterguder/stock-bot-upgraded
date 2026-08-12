"""Execution-journal writer + schema owner.

Extracted verbatim from stock_bot_1h.py (decomposition Stage 3). This module is
the AUTHORITATIVE owner of the execution-journal schema (_EXECUTION_JOURNAL_FIELDS):
adding a column here triggers the one-time blank-pad migration of any existing
CSV (see _migrate_execution_journal_if_needed). Downstream writers/readers must
read the file's actual header, never assume this list.

Imports STRATEGY_VERSION from bot_config (not stock_bot_1h), so there is no
circular import. stock_bot_1h re-exports every name here, so the 13 internal
call sites and external importers keep working unchanged.
"""
import csv
import datetime
import os

from bot_config import STRATEGY_VERSION


EXECUTION_LOG_FILE = f"execution_journal_{STRATEGY_VERSION.lower()}.csv"

# Authoritative journal schema. Adding a column requires a one-time
# migration of any existing CSV; see _migrate_execution_journal_if_needed.
_EXECUTION_JOURNAL_FIELDS = [
    "timestamp", "strategy_version", "event_type", "symbol",
    "direction", "status", "qty",
    "entry", "sl", "tp",
    "risk_pct", "risk_amount", "notional",
    "reason", "client_order_id", "alpaca_order_id",
    # ---- entry-time signal metadata (lets the exporter / analyzer
    # bucket trades by setup_rank / atr_regime / hour_of_day without
    # adjacency-pairing PENDING_QUEUED rows) ----
    "setup_rank", "atr_at_signal", "signal_bar_time",
    "hour_of_day", "risk_per_share",
    # ---- safety-recovery diagnostic fields (verified outcome events) ----
    "position_qty", "active_stop_qty", "active_stop_price",
    "protection_status_before", "protection_status_after",
    "recovery_action_taken", "recovery_order_id",
    "broker_poll_attempts", "reason_detail",
    # ---- Stage 4A entry-time setup metadata (instrumentation only) ----
    # Appended at the end so older journals migrate by blank-padding (see
    # _migrate_execution_journal_if_needed). signal_bar_time already exists
    # above and is intentionally not duplicated here.
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
    "signal_bar_close_time",
    # ---- strategy epoch (prospective only) ----
    # Appended LAST so an existing journal migrates by blank-padding. Stamped
    # on ORDER_SUBMITTED so the exporter can join it by client_order_id and
    # readiness can scope to the current strategy. Pre-epoch rows migrate as
    # blank and stay blank: history is never rewritten, and a blank epoch can
    # never match the current epoch (fail closed).
    "strategy_epoch_id",
    # Identity of the epoch-defining config subset, FROZEN when the entry was
    # queued. Appended LAST so an existing journal migrates by blank-padding.
    # Written on PENDING_QUEUED and carried verbatim onto ORDER_SUBMITTED, so a
    # filled trade can still prove which configuration planned it after the
    # pending record has been consumed and the live config has moved on.
    # Descriptive evidence only - nothing gates on it. Pre-fix rows migrate as
    # blank and STAY blank: an unprovable identity is never reconstructed.
    "strategy_epoch_config_identity",
    # ---- same-session ownership (forensic) ----
    # Close instant of the regular trading session that owned a pending order,
    # frozen at queue time. Appended LAST so an existing journal migrates by
    # blank-padding. Carried on PENDING_QUEUED, on the ORDER_SUBMITTED that
    # consumes the pending, and on every terminal pending expiry, so the whole
    # lifecycle stays provable AFTER the pending record itself is deleted -
    # which is the only place the value otherwise lived. Pre-existing rows
    # migrate blank and stay blank; the value is never reconstructed later.
    "pending_session_close_utc",
]


def _migrate_execution_journal_if_needed(path, fields):
    """Pad an existing CSV with blanks for any new trailing columns.

    No-op if file is missing, header already matches, or header is
    unrecognized (in which case we leave the file alone rather than
    risk corrupting it). Live trading never raises from here.
    """
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            try:
                existing_header = next(reader)
            except StopIteration:
                return
            existing_rows = list(reader)
    except Exception as e:
        print(
            f"[JOURNAL MIGRATE WARN] could not read {path} "
            f"({type(e).__name__}:{e}); leaving as-is"
        )
        return

    if existing_header == fields:
        return
    if existing_header != fields[: len(existing_header)]:
        # Unknown header layout - don't rewrite. New rows will still
        # write with the new schema; analytics may treat the file as
        # mixed-schema, but the bot keeps running.
        print(
            f"[JOURNAL MIGRATE WARN] {path} header does not prefix-match "
            f"current schema; leaving file as-is. Rotate the file if "
            f"you want a clean schema."
        )
        return

    pad = len(fields) - len(existing_header)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(fields)
            for r in existing_rows:
                w.writerow(r + [""] * pad)
        os.replace(tmp, path)
        print(
            f"[JOURNAL MIGRATE] {path}: padded existing rows with "
            f"{pad} new columns ({', '.join(fields[len(existing_header):])})"
        )
    except Exception as e:
        print(
            f"[JOURNAL MIGRATE WARN] failed to rewrite {path} "
            f"({type(e).__name__}:{e}); leaving as-is"
        )


_JOURNAL_MIGRATION_DONE = False


def append_execution_journal(event_type, symbol, **data):
    global _JOURNAL_MIGRATION_DONE
    if not _JOURNAL_MIGRATION_DONE:
        _migrate_execution_journal_if_needed(
            EXECUTION_LOG_FILE, _EXECUTION_JOURNAL_FIELDS
        )
        _JOURNAL_MIGRATION_DONE = True

    file_exists = os.path.exists(EXECUTION_LOG_FILE)

    row = {f: "" for f in _EXECUTION_JOURNAL_FIELDS}
    row["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    row["strategy_version"] = STRATEGY_VERSION
    row["event_type"] = event_type
    row["symbol"] = symbol
    for k in _EXECUTION_JOURNAL_FIELDS:
        if k in data and data[k] is not None and data[k] != "":
            row[k] = data[k]

    try:
        with open(EXECUTION_LOG_FILE, "a", newline="") as f:
            writer = csv.DictWriter(
                f, fieldnames=_EXECUTION_JOURNAL_FIELDS, extrasaction="ignore"
            )
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        # Logging must never break trading. Surface and continue.
        print(f"[JOURNAL WARN] write failed ({type(e).__name__}:{e})")


def log_data(symbol, cache, api_called, **extra):
    parts = [f"symbol={symbol}", f"cache={cache}", f"api_called={api_called}"]
    for k, v in extra.items():
        parts.append(f"{k}={v}")
    print(f"[DATA] {' '.join(parts)}")
