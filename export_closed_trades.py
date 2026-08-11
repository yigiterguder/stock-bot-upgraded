"""Export closed Alpaca trades to closed_trades.csv (append-only).

Reconciles entries and exits for every fully closed position the bot has
produced. One row per round-trip. Existing rows are preserved.

Cases handled
-------------
1. Bracket parent + filled TP leg          -> exit_reason="take_profit"
2. Bracket parent + filled SL leg          -> exit_reason="stop_loss"
3. Stop-only entry closed by filled stop   -> exit_reason="stop_loss"
4. Stop-only entry closed by filled FLATTEN
   market order (manage_stop_only_take_profit
   or other manual flatten)                -> exit_reason="take_profit"
                                              when price reached the 2R
                                              target derived from the
                                              recovered SL; otherwise
                                              exit_reason="manual_flatten"
5. Position with a working/non-filled exit -> NO row written; counted as
   ``exit_pending`` so analytics don't see a phantom close.
6. Duplicate prevention                    -> dedup key is the entry's
   ``client_order_id`` (fallback: entry alpaca order id). Safe to schedule
   daily with overlapping --days windows.

Schema written
--------------
opened_at, closed_at, symbol, direction, setup_rank, qty,
entry_price, exit_price, sl_price, tp_price, exit_reason,
realized_pnl, atr_at_signal, hour_of_day, client_order_id,
entry_order_id, exit_order_id, r_multiple

`entry_order_id`, `exit_order_id`, `r_multiple` are new vs prior schema;
old 15-column files are auto-migrated in place on first run.

Joins from execution_journal_*.csv:
- ``setup_rank`` is parsed from PENDING_QUEUED rows
  (``reason="setup_rank=A|B"``) and matched to the next ORDER_SUBMITTED
  row for the same symbol+direction.
- ``atr_at_signal`` is taken from a journal column when present, otherwise
  derived as ``|entry - sl| / STOP_LOSS_ATR_MULT`` from ORDER_SUBMITTED.

This script never places orders. It is read-only against Alpaca.
"""
from __future__ import annotations

import argparse
import csv
import datetime
import glob
import os
import sys
from typing import Dict, List, Optional, Set, Tuple


FIELDS = [
    "opened_at", "closed_at", "symbol", "direction", "setup_rank", "qty",
    "entry_price", "exit_price", "sl_price", "tp_price", "exit_reason",
    "realized_pnl", "atr_at_signal", "hour_of_day", "client_order_id",
    "entry_order_id", "exit_order_id", "r_multiple",
    # ---- Stage 4A entry-time setup metadata (instrumentation only) ----
    # Joined from the ORDER_SUBMITTED journal row by client_order_id. Old
    # closed_trades.csv files migrate by blank-padding these columns; legacy
    # rows keep blanks (history is never rewritten).
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
    "signal_bar_time", "signal_bar_close_time",
    # ---- strategy epoch (prospective only) ----
    # Stamped on ORDER_SUBMITTED at entry time and joined by client_order_id.
    # Historical rows migrate as blank and stay blank: a blank epoch can never
    # match the current epoch, so pre-epoch trades are excluded fail-closed.
    "strategy_epoch_id",
    # Config identity frozen when the entry was QUEUED, carried here from the
    # ORDER_SUBMITTED journal row via the same client_order_id join. It is
    # never derived from the current strategy_config.json: a trade whose entry
    # row predates this column exports blank and stays blank, because an
    # identity that cannot be proven must not be claimed.
    "strategy_epoch_config_identity",
]

# Stage 4A metadata columns carried verbatim from the ORDER_SUBMITTED journal
# row into closed_trades.csv. Names match the bot's journal columns.
_SETUP_METADATA_FIELDS = [
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
    "signal_bar_time", "signal_bar_close_time",
    "strategy_epoch_id",
    "strategy_epoch_config_identity",
]

# Mirrors stock_bot_1h.STOP_LOSS_ATR_MULT. Used only to back-derive
# atr_at_signal from (entry - sl) when the journal does not carry an
# explicit atr_at_signal column.
STOP_LOSS_ATR_MULT = 1.5

# ---- Execution journal append (BRACKET_EXIT_RECONCILED) ----------------
# The bot (stock_bot_1h.py) is the authoritative owner of the execution
# journal schema. This script only appends to an existing journal using
# the file's own header so we never widen the schema from here.

EXEC_JOURNAL_DEFAULT = "execution_journal_stock_1h_v1.csv"
EXEC_JOURNAL_STRATEGY_VERSION = "STOCK_1H_V1"
# Fallback schema, used only when no journal file exists yet.
EXEC_JOURNAL_FIELDS_FALLBACK = [
    "timestamp", "strategy_version", "event_type", "symbol",
    "direction", "status", "qty",
    "entry", "sl", "tp",
    "risk_pct", "risk_amount", "notional",
    "reason", "client_order_id", "alpaca_order_id",
    "setup_rank", "atr_at_signal", "signal_bar_time",
    "hour_of_day", "risk_per_share",
    "position_qty", "active_stop_qty", "active_stop_price",
    "protection_status_before", "protection_status_after",
    "recovery_action_taken", "recovery_order_id",
    "broker_poll_attempts", "reason_detail",
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
    "signal_bar_close_time",
]


def _journal_header_or_default(path: str) -> Tuple[List[str], bool]:
    """Return (fields, file_exists). Reads the file's actual header so
    this script never widens the journal — the bot owns the schema.
    """
    if not os.path.exists(path):
        return list(EXEC_JOURNAL_FIELDS_FALLBACK), False
    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            try:
                header = next(reader)
            except StopIteration:
                return list(EXEC_JOURNAL_FIELDS_FALLBACK), False
        return header, True
    except Exception as e:
        print(f"[export] warning: could not read header of {path} "
              f"({type(e).__name__}:{e})", file=sys.stderr)
        return list(EXEC_JOURNAL_FIELDS_FALLBACK), False


def _append_bracket_exit_reconciled_event(
    path: str,
    row: dict,
    journal_lookup: Dict[str, dict],
) -> bool:
    """Append a BRACKET_EXIT_RECONCILED row for a freshly reconciled bracket.

    The event timestamp is the broker's exit fill time (`closed_at`) so
    `run_analysis.py --since-mode event` correctly catches broker-side
    exits by when the broker actually filled the leg, not when this
    script ran.

    Returns True on successful write.
    """
    try:
        fields, file_exists = _journal_header_or_default(path)
        out = {f: "" for f in fields}

        client_order_id = (row.get("client_order_id") or "")
        j = journal_lookup.get(client_order_id, {}) if client_order_id else {}
        signal_bar_time = (j.get("signal_bar_time") or "") if isinstance(j, dict) else ""

        entry = row.get("entry_price", "")
        sl = row.get("sl_price", "")
        risk_per_share: object = ""
        if entry not in ("", None) and sl not in ("", None):
            try:
                risk_per_share = round(abs(float(entry) - float(sl)), 6)
            except (TypeError, ValueError):
                risk_per_share = ""

        exit_price = row.get("exit_price", "")
        realized_pnl = row.get("realized_pnl", "")
        r_multiple = row.get("r_multiple", "")
        exit_order_id = (row.get("exit_order_id") or "")
        detail_parts: List[str] = []
        if exit_price not in ("", None):
            detail_parts.append(f"exit={exit_price}")
        if realized_pnl not in ("", None):
            detail_parts.append(f"realized_pnl={realized_pnl}")
        if r_multiple not in ("", None):
            detail_parts.append(f"r_multiple={r_multiple}")
        if exit_order_id:
            detail_parts.append(f"exit_order_id={exit_order_id}")
        reason_detail = " ".join(detail_parts)

        seed = {
            "timestamp":         row.get("closed_at", "") or "",
            "strategy_version":  EXEC_JOURNAL_STRATEGY_VERSION,
            "event_type":        "BRACKET_EXIT_RECONCILED",
            "symbol":            row.get("symbol", "") or "",
            "direction":         row.get("direction", "") or "",
            "status":            "filled",
            "qty":               row.get("qty", ""),
            "entry":             entry,
            "sl":                sl,
            "tp":                row.get("tp_price", ""),
            "reason":            row.get("exit_reason", "") or "",
            "client_order_id":   client_order_id,
            "alpaca_order_id":   row.get("entry_order_id", "") or "",
            "setup_rank":        row.get("setup_rank", "") or "",
            "atr_at_signal":     row.get("atr_at_signal", ""),
            "signal_bar_time":   signal_bar_time,
            "hour_of_day":       row.get("hour_of_day", ""),
            "risk_per_share":    risk_per_share,
            "reason_detail":     reason_detail,
        }
        for k, v in seed.items():
            if k in out and v not in (None, ""):
                out[k] = v

        with open(path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            if not file_exists:
                writer.writeheader()
            writer.writerow(out)
        return True
    except Exception as e:
        print(f"[export] BRACKET_EXIT_RECONCILED write failed "
              f"({type(e).__name__}:{e})", file=sys.stderr)
        return False


# ---- Alpaca client -----------------------------------------------------

def _get_trading_client(paper: bool):
    from alpaca.trading.client import TradingClient
    api_key = os.environ.get("ALPACA_API_KEY", "")
    api_secret = os.environ.get("ALPACA_API_SECRET", "")
    if not api_key or not api_secret:
        raise SystemExit(
            "Set ALPACA_API_KEY and ALPACA_API_SECRET environment variables."
        )
    return TradingClient(api_key, api_secret, paper=paper)


def _fetch_closed_orders(client, after: datetime.datetime, page_size: int = 500) -> list:
    """Page through CLOSED orders newer than `after`. Newest-first.

    Uses `until` as a cursor: each request asks for orders with `submitted_at`
    strictly older than the oldest order from the previous page.
    """
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus

    all_orders: list = []
    cursor: Optional[datetime.datetime] = None

    while True:
        kwargs = dict(
            status=QueryOrderStatus.CLOSED,
            limit=page_size,
            nested=True,
            direction="desc",
            after=after,
        )
        if cursor is not None:
            kwargs["until"] = cursor
        try:
            req = GetOrdersRequest(**kwargs)
        except TypeError:
            kwargs.pop("nested", None)
            kwargs.pop("direction", None)
            req = GetOrdersRequest(**kwargs)

        page = list(client.get_orders(filter=req))
        if not page:
            break
        all_orders.extend(page)
        if len(page) < page_size:
            break
        oldest = min(_dt_or_min(o.submitted_at) for o in page)
        cursor = oldest - datetime.timedelta(microseconds=1)
        if cursor <= after:
            break
    return all_orders


def _fetch_open_orders(client) -> list:
    """All currently working orders. Used to flag exit_pending."""
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus

    try:
        req = GetOrdersRequest(status=QueryOrderStatus.OPEN, nested=True)
    except TypeError:
        req = GetOrdersRequest(status=QueryOrderStatus.OPEN)
    try:
        return list(client.get_orders(filter=req))
    except Exception as e:
        print(f"[export] warning: get open orders failed: {type(e).__name__}:{e}",
              file=sys.stderr)
        return []


# ---- Order classification ---------------------------------------------

def _is_bracket_parent(o) -> bool:
    return "bracket" in _enum_str(getattr(o, "order_class", None))


def _coid(o) -> str:
    return (getattr(o, "client_order_id", "") or "")


def _is_safety_stop(o) -> bool:
    return _coid(o).lower().startswith("safety_sl_")


def _is_flatten(o) -> bool:
    return _coid(o).lower().startswith("flatten_")


def _classify(o) -> str:
    """One of: 'bracket_entry', 'plain_entry', 'safety_stop', 'flatten', 'skip'."""
    if _is_bracket_parent(o):
        return "bracket_entry"
    if _is_safety_stop(o):
        return "safety_stop"
    if _is_flatten(o):
        return "flatten"
    otype = _order_type(o)
    if "stop" in otype or ("limit" in otype and "stop" not in otype):
        # Standalone stop / limit order without our known prefix — not part
        # of the bot's entry path. Treat as skip so it doesn't pose as an entry.
        return "skip"
    return "plain_entry"


# ---- Bracket pairing ---------------------------------------------------

def _pair_bracket(parent) -> Optional[Tuple[object, str]]:
    """Return (closing_leg, exit_reason) or None if the trade isn't decided."""
    legs = list(getattr(parent, "legs", None) or [])
    if not legs:
        return None
    filled_legs = [l for l in legs if _status(l) == "filled"]
    if not filled_legs:
        return None
    leg = filled_legs[0]
    leg_type = _order_type(leg)
    if "stop" in leg_type:
        return leg, "stop_loss"
    if "limit" in leg_type:
        return leg, "take_profit"
    return leg, "unknown"


def _sl_stop_price(parent) -> Optional[float]:
    for l in getattr(parent, "legs", None) or []:
        if "stop" in _order_type(l):
            return _to_float(getattr(l, "stop_price", None))
    return None


def _tp_limit_price(parent) -> Optional[float]:
    for l in getattr(parent, "legs", None) or []:
        if "limit" in _order_type(l) and "stop" not in _order_type(l):
            return _to_float(getattr(l, "limit_price", None))
    return None


# ---- Journal join ------------------------------------------------------

def _build_journal_lookup(journal_glob: str) -> Dict[str, dict]:
    """Map client_order_id -> {setup_rank, atr_at_signal, sl, tp, entry, qty}.

    Walks each journal chronologically. PENDING_QUEUED rows carry
    ``setup_rank=X`` in the ``reason`` column but no client_order_id.
    ORDER_SUBMITTED rows carry the client_order_id but no setup_rank. We
    pair them by symbol+direction adjacency: each PENDING_QUEUED becomes
    the pending setup_rank for its (symbol, direction); the next
    ORDER_SUBMITTED for that pair consumes it.

    atr_at_signal is taken from an explicit column if present, else
    derived from |entry - sl| / STOP_LOSS_ATR_MULT.
    """
    lookup: Dict[str, dict] = {}

    paths = sorted(glob.glob(journal_glob))
    for path in paths:
        rows: List[dict] = []
        try:
            with open(path, "r", newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
        except Exception as e:
            print(f"[export] warning: could not read {path}: {type(e).__name__}:{e}",
                  file=sys.stderr)
            continue

        rows.sort(key=lambda r: r.get("timestamp") or "")

        # (symbol, direction) -> latest pending setup_rank waiting to be
        # bound to the next ORDER_SUBMITTED for that pair.
        pending_rank: Dict[Tuple[str, str], str] = {}

        for r in rows:
            event = (r.get("event_type") or "").upper()
            sym = (r.get("symbol") or "").upper()
            direction = (r.get("direction") or "").upper()

            if event == "PENDING_QUEUED":
                reason = r.get("reason") or ""
                rank = ""
                for tok in reason.split(";"):
                    tok = tok.strip()
                    if tok.lower().startswith("setup_rank="):
                        rank = tok.split("=", 1)[1].strip().upper()
                        break
                if rank:
                    pending_rank[(sym, direction)] = rank
                continue

            if event == "ORDER_SUBMITTED":
                coid = (r.get("client_order_id") or "").strip()
                if not coid:
                    continue
                # Prefer the direct setup_rank column on ORDER_SUBMITTED
                # (added by the bot post-fix). Fall back to PENDING_QUEUED
                # adjacency-pairing for older rows that didn't carry the
                # column yet — that's why we don't pop unconditionally.
                direct_rank = (r.get("setup_rank") or "").strip().upper()
                if direct_rank:
                    pending_rank.pop((sym, direction), None)
                    rank = direct_rank
                else:
                    rank = pending_rank.pop((sym, direction), "")
                entry = _to_float(r.get("entry"))
                sl = _to_float(r.get("sl"))
                tp = _to_float(r.get("tp"))
                qty = _to_float(r.get("qty"))
                atr = _to_float(r.get("atr_at_signal"))
                if atr is None and entry is not None and sl is not None:
                    dist = abs(entry - sl)
                    if STOP_LOSS_ATR_MULT > 0 and dist > 0:
                        atr = dist / STOP_LOSS_ATR_MULT
                signal_bar_time = (r.get("signal_bar_time") or "").strip()
                entry_meta = {
                    "setup_rank": rank,
                    "atr_at_signal": atr,
                    "sl": sl,
                    "tp": tp,
                    "entry": entry,
                    "qty": qty,
                    "signal_bar_time": signal_bar_time,
                }
                # Stage 4A: carry every setup-metadata column straight through
                # (blank when the journal row predates these columns).
                for f in _SETUP_METADATA_FIELDS:
                    entry_meta[f] = (r.get(f) or "").strip()
                lookup[coid] = entry_meta
    return lookup


# ---- CSV helpers (auto-migrate, read keys, append) ---------------------

def _read_existing_keys(out_path: str) -> Set[str]:
    """Return the set of dedup keys (entry client_order_id or order id)."""
    keys: Set[str] = set()
    if not os.path.isfile(out_path):
        return keys
    try:
        with open(out_path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                key = (row.get("client_order_id") or row.get("entry_order_id") or "").strip()
                if key:
                    keys.add(key)
    except Exception as e:
        print(f"[export] warning: could not read {out_path}: {type(e).__name__}:{e}",
              file=sys.stderr)
    return keys


def _migrate_schema_if_needed(out_path: str) -> None:
    """If `out_path` exists with an older schema, rewrite it with new headers.

    Old rows are padded with blanks for the new columns. If the existing
    header doesn't share a common prefix with FIELDS, refuse rather than
    risk corrupting an unrelated CSV.
    """
    if not os.path.isfile(out_path):
        return
    with open(out_path, "r", newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        try:
            existing_header = next(reader)
        except StopIteration:
            return
        existing_rows = list(reader)

    if existing_header == FIELDS:
        return

    # Accept headers that are a prefix of FIELDS (additive migration only).
    if existing_header != FIELDS[: len(existing_header)]:
        raise SystemExit(
            f"[export] refusing to migrate: {out_path} has unrecognized header\n"
            f"  existing: {existing_header}\n"
            f"  expected: prefix of {FIELDS}\n"
            f"Back up and remove the file, then re-run."
        )

    # Pad each row with blanks for the new columns and rewrite in place.
    pad_count = len(FIELDS) - len(existing_header)
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(FIELDS)
        for row in existing_rows:
            w.writerow(row + [""] * pad_count)
    os.replace(tmp_path, out_path)
    print(
        f"[export] migrated {out_path}: added "
        f"{', '.join(FIELDS[len(existing_header):])}"
    )


def _append_rows(out_path: str, rows: List[dict]) -> None:
    new_file = not os.path.isfile(out_path)
    if not new_file:
        with open(out_path, "r", newline="", encoding="utf-8") as f:
            existing = csv.DictReader(f)
            existing_fields = list(existing.fieldnames or [])
        if existing_fields and existing_fields != FIELDS:
            raise SystemExit(
                f"[export] refusing to append: {out_path} has header "
                f"{existing_fields!r} but this exporter writes {FIELDS!r}."
            )
    with open(out_path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new_file:
            w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in FIELDS})


# ---- Misc helpers ------------------------------------------------------

def _enum_str(v) -> str:
    if v is None:
        return ""
    return str(getattr(v, "value", v)).lower()


def _status(o) -> str:
    return _enum_str(getattr(o, "status", None))


def _order_type(o) -> str:
    return _enum_str(
        getattr(o, "order_type", None) or getattr(o, "type", None)
    )


def _to_float(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _round(v, ndigits) -> float:
    return round(float(v), ndigits)


def _dt_or_none(v) -> Optional[datetime.datetime]:
    if v is None:
        return None
    if isinstance(v, datetime.datetime):
        return v if v.tzinfo else v.replace(tzinfo=datetime.timezone.utc)
    if isinstance(v, str):
        try:
            dt = datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            return None
    return None


def _dt_or_min(v) -> datetime.datetime:
    return _dt_or_none(v) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


def _iso(dt: Optional[datetime.datetime]) -> str:
    if dt is None:
        return ""
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


# ---- Reconciliation ----------------------------------------------------

class _Skip:
    """Counters for skip categories shown in the run summary."""
    def __init__(self) -> None:
        self.exit_pending = 0
        self.no_matching_entry = 0
        self.no_filled_exit = 0
        self.already_in_csv = 0
        self.missing_setup_join = 0
        self.bracket_exit_events_written = 0


def _opposite(direction: str) -> str:
    return "SELL" if direction == "BUY" else "BUY" if direction == "SELL" else ""


def _build_bracket_row(
    parent,
    journal_lookup: Dict[str, dict],
    skip: _Skip,
) -> Optional[dict]:
    if _status(parent) != "filled":
        return None

    pair = _pair_bracket(parent)
    if pair is None:
        return None
    closing_leg, exit_reason = pair

    side = _enum_str(getattr(parent, "side", None)).upper()
    if side not in ("BUY", "SELL"):
        return None

    entry_price = _to_float(getattr(parent, "filled_avg_price", None))
    exit_price = _to_float(getattr(closing_leg, "filled_avg_price", None))
    qty = _to_float(
        getattr(parent, "filled_qty", None) or getattr(parent, "qty", None)
    )
    if entry_price is None or exit_price is None or not qty or qty <= 0:
        return None

    sl_price = _sl_stop_price(parent)
    tp_price = _tp_limit_price(parent)

    return _finalize_row(
        symbol=getattr(parent, "symbol", "") or "",
        direction=side,
        qty=qty,
        entry_price=entry_price,
        exit_price=exit_price,
        sl_price=sl_price,
        tp_price=tp_price,
        exit_reason=exit_reason,
        opened_dt=_dt_or_none(getattr(parent, "filled_at", None))
        or _dt_or_none(getattr(parent, "submitted_at", None)),
        closed_dt=_dt_or_none(getattr(closing_leg, "filled_at", None)),
        client_order_id=_coid(parent),
        entry_order_id=str(getattr(parent, "id", "") or ""),
        exit_order_id=str(getattr(closing_leg, "id", "") or ""),
        journal_lookup=journal_lookup,
        skip=skip,
    )


def _build_paired_row(
    entry,
    exit_o,
    exit_reason: str,
    journal_lookup: Dict[str, dict],
    skip: _Skip,
    fallback_sl: Optional[float] = None,
) -> Optional[dict]:
    side = _enum_str(getattr(entry, "side", None)).upper()
    if side not in ("BUY", "SELL"):
        return None

    entry_price = _to_float(getattr(entry, "filled_avg_price", None))
    exit_price = _to_float(getattr(exit_o, "filled_avg_price", None))
    qty = _to_float(
        getattr(entry, "filled_qty", None) or getattr(entry, "qty", None)
    )
    if entry_price is None or exit_price is None or not qty or qty <= 0:
        return None

    sl_price: Optional[float] = None
    if exit_reason == "stop_loss":
        sl_price = _to_float(getattr(exit_o, "stop_price", None))
    if sl_price is None:
        sl_price = fallback_sl
    if sl_price is None:
        # Last resort: pull from journal.
        j = journal_lookup.get(_coid(entry), {})
        sl_price = j.get("sl") if isinstance(j, dict) else None

    # Distinguish manual_flatten vs take_profit when the exit was a flatten.
    if exit_reason == "manual" and sl_price is not None:
        risk = abs(entry_price - sl_price)
        if risk > 0:
            tp_target = (
                entry_price + 2 * risk if side == "BUY"
                else entry_price - 2 * risk
            )
            hit_tp = (
                exit_price >= tp_target if side == "BUY"
                else exit_price <= tp_target
            )
            exit_reason = "take_profit" if hit_tp else "manual_flatten"
        else:
            exit_reason = "manual_flatten"
    elif exit_reason == "manual":
        exit_reason = "manual_flatten"

    j = journal_lookup.get(_coid(entry), {})
    tp_price = j.get("tp") if isinstance(j, dict) else None

    return _finalize_row(
        symbol=getattr(entry, "symbol", "") or "",
        direction=side,
        qty=qty,
        entry_price=entry_price,
        exit_price=exit_price,
        sl_price=sl_price,
        tp_price=tp_price,
        exit_reason=exit_reason,
        opened_dt=_dt_or_none(getattr(entry, "filled_at", None))
        or _dt_or_none(getattr(entry, "submitted_at", None)),
        closed_dt=_dt_or_none(getattr(exit_o, "filled_at", None)),
        client_order_id=_coid(entry),
        entry_order_id=str(getattr(entry, "id", "") or ""),
        exit_order_id=str(getattr(exit_o, "id", "") or ""),
        journal_lookup=journal_lookup,
        skip=skip,
    )


def _finalize_row(
    *,
    symbol: str,
    direction: str,
    qty: float,
    entry_price: float,
    exit_price: float,
    sl_price: Optional[float],
    tp_price: Optional[float],
    exit_reason: str,
    opened_dt: Optional[datetime.datetime],
    closed_dt: Optional[datetime.datetime],
    client_order_id: str,
    entry_order_id: str,
    exit_order_id: str,
    journal_lookup: Dict[str, dict],
    skip: _Skip,
) -> dict:
    if direction == "BUY":
        realized_pnl = (exit_price - entry_price) * qty
    else:
        realized_pnl = (entry_price - exit_price) * qty

    journal = journal_lookup.get(client_order_id, {}) if client_order_id else {}
    setup_rank = (journal.get("setup_rank") or "").upper()
    atr_at_signal = journal.get("atr_at_signal")
    if not setup_rank:
        skip.missing_setup_join += 1

    r_multiple: Optional[float] = None
    if sl_price is not None:
        risk_per_share = abs(entry_price - sl_price)
        if risk_per_share > 0 and qty > 0:
            r_multiple = realized_pnl / (risk_per_share * qty)

    hour_of_day = opened_dt.hour if opened_dt is not None else ""

    row = {
        "opened_at":      _iso(opened_dt),
        "closed_at":      _iso(closed_dt),
        "symbol":         symbol,
        "direction":      direction,
        "setup_rank":     setup_rank,
        "qty":            _round(qty, 6),
        "entry_price":    _round(entry_price, 4),
        "exit_price":     _round(exit_price, 4),
        "sl_price":       _round(sl_price, 4) if sl_price is not None else "",
        "tp_price":       _round(tp_price, 4) if tp_price is not None else "",
        "exit_reason":    exit_reason,
        "realized_pnl":   _round(realized_pnl, 2),
        "atr_at_signal":  _round(atr_at_signal, 6) if atr_at_signal is not None else "",
        "hour_of_day":    hour_of_day,
        "client_order_id": client_order_id,
        "entry_order_id": entry_order_id,
        "exit_order_id":  exit_order_id,
        "r_multiple":     _round(r_multiple, 4) if r_multiple is not None else "",
    }
    # Stage 4A: attach entry-time setup metadata from the journal join (blank
    # when the trade's ORDER_SUBMITTED row predates these columns).
    for f in _SETUP_METADATA_FIELDS:
        row[f] = (journal.get(f) or "") if isinstance(journal, dict) else ""
    return row


def _find_canceled_safety_sl(
    canceled_safety_stops: List,
    symbol: str,
    direction: str,
    entry_dt: Optional[datetime.datetime],
    exit_dt: Optional[datetime.datetime],
) -> Optional[float]:
    """For a flatten exit, recover the sl_price from the canceled stop that
    was active during the trade. Returns the stop_price or None.
    """
    opp = _opposite(direction)
    if not opp or not entry_dt:
        return None
    for s in canceled_safety_stops:
        if (getattr(s, "symbol", "") or "") != symbol:
            continue
        if _enum_str(getattr(s, "side", None)).upper() != opp:
            continue
        sub = _dt_or_none(getattr(s, "submitted_at", None))
        if sub is None or sub < entry_dt:
            continue
        if exit_dt is not None and sub > exit_dt:
            continue
        sp = _to_float(getattr(s, "stop_price", None))
        if sp is not None:
            return sp
    return None


def _has_pending_exit(
    open_orders_by_symbol: Dict[str, list],
    symbol: str,
    direction: str,
) -> bool:
    """Working order on `symbol` whose side is opposite the entry direction."""
    opp = _opposite(direction)
    if not opp:
        return False
    for o in open_orders_by_symbol.get(symbol, []):
        if _enum_str(getattr(o, "side", None)).upper() == opp:
            return True
    return False


def _reconcile(
    closed_orders: list,
    open_orders_by_symbol: Dict[str, list],
    journal_lookup: Dict[str, dict],
    seen_keys: Set[str],
    only_symbol: Optional[str],
    skip: _Skip,
    journal_path: Optional[str] = None,
) -> List[dict]:
    """Pair entries with exits per symbol and return rows ready to write.

    When `journal_path` is set, a BRACKET_EXIT_RECONCILED row is appended
    to that execution journal for every freshly-reconciled broker-side
    bracket exit. Rows that were already in closed_trades.csv (dedup hit)
    do not re-emit.
    """

    # Per-symbol ordered list of every CLOSED order, sorted by filled_at then
    # submitted_at. We iterate this twice: once for chronological pairing,
    # once for the canceled-safety_sl fallback used by manual flattens.
    by_symbol: Dict[str, List] = {}
    for o in closed_orders:
        sym = getattr(o, "symbol", "") or ""
        if not sym:
            continue
        if only_symbol and sym != only_symbol:
            continue
        by_symbol.setdefault(sym, []).append(o)

    rows: List[dict] = []

    for sym, orders in by_symbol.items():
        orders.sort(key=lambda o: (
            _dt_or_min(getattr(o, "filled_at", None)),
            _dt_or_min(getattr(o, "submitted_at", None)),
        ))

        canceled_safety_stops = [
            o for o in orders
            if _is_safety_stop(o)
            and _status(o) in {"canceled", "expired", "rejected"}
        ]

        # FIFO queue of open entries on this symbol, by direction.
        open_entries: List[object] = []

        for o in orders:
            cls = _classify(o)

            if cls == "skip":
                continue

            if cls == "bracket_entry":
                # Brackets are self-contained. Build the row inline.
                key = _coid(o) or str(getattr(o, "id", "") or "")
                if key and key in seen_keys:
                    skip.already_in_csv += 1
                    continue
                if _status(o) != "filled":
                    skip.no_filled_exit += 1
                    continue
                pair = _pair_bracket(o)
                if pair is None:
                    # Parent filled but no leg filled yet. Either manual cleanup
                    # or still in flight — flag accordingly.
                    if _has_pending_exit(open_orders_by_symbol, sym,
                                         _enum_str(getattr(o, "side", "")).upper()):
                        skip.exit_pending += 1
                    else:
                        skip.no_filled_exit += 1
                    continue
                row = _build_bracket_row(o, journal_lookup, skip)
                if row is not None:
                    rows.append(row)
                    if key:
                        seen_keys.add(key)
                    if journal_path:
                        if _append_bracket_exit_reconciled_event(
                            path=journal_path,
                            row=row,
                            journal_lookup=journal_lookup,
                        ):
                            skip.bracket_exit_events_written += 1
                continue

            if cls == "plain_entry":
                if _status(o) != "filled":
                    continue
                open_entries.append(o)
                continue

            if cls in ("safety_stop", "flatten"):
                if _status(o) != "filled":
                    continue

                exit_side = _enum_str(getattr(o, "side", "")).upper()
                expected_entry_side = _opposite(exit_side)

                # Pop the oldest matching open entry (FIFO).
                entry = None
                for i, e in enumerate(open_entries):
                    if _enum_str(getattr(e, "side", "")).upper() == expected_entry_side:
                        entry = open_entries.pop(i)
                        break

                if entry is None:
                    skip.no_matching_entry += 1
                    continue

                key = _coid(entry) or str(getattr(entry, "id", "") or "")
                if key and key in seen_keys:
                    skip.already_in_csv += 1
                    continue

                exit_reason_seed = "stop_loss" if cls == "safety_stop" else "manual"

                fallback_sl = None
                if cls == "flatten":
                    fallback_sl = _find_canceled_safety_sl(
                        canceled_safety_stops,
                        sym,
                        expected_entry_side,
                        _dt_or_none(getattr(entry, "filled_at", None)),
                        _dt_or_none(getattr(o, "filled_at", None)),
                    )

                row = _build_paired_row(
                    entry, o, exit_reason_seed, journal_lookup, skip,
                    fallback_sl=fallback_sl,
                )
                if row is not None:
                    rows.append(row)
                    if key:
                        seen_keys.add(key)
                continue

        # Any open entry left without a paired exit: position not closed yet.
        for e in open_entries:
            entry_side = _enum_str(getattr(e, "side", "")).upper()
            if _has_pending_exit(open_orders_by_symbol, sym, entry_side):
                skip.exit_pending += 1
            else:
                skip.no_filled_exit += 1

    return rows


# ---- main --------------------------------------------------------------

def _finalize_telemetry_closures(out_path: str) -> None:
    """Close prospective telemetry episodes whose trade is now persisted.

    OBSERVATIONAL ONLY - never raises, never touches the CSV, never changes the
    exporter's exit code.

    Reconciles ALL persisted rows against the active episodes derived from the
    telemetry JSONL, not just this run's ``new_rows``. That is what recovers the
    case where the CSV append succeeded on an earlier run but telemetry
    finalization failed: the row is correctly deduped out of ``new_rows``, yet
    its episode is still open. The deterministic CLOSURE event_id makes a
    repeated finalization a no-op.

    Historical trades that never had a prospective ENTRY event have no active
    episode, so no synthetic closure is ever emitted for them.
    """
    try:
        from state import execution_telemetry as tel
    except Exception as e:  # noqa: BLE001 - observational
        print(f"[TELEMETRY WARN] module unavailable: {type(e).__name__}",
              file=sys.stderr)
        return

    try:
        path = tel.telemetry_path()
        if not os.path.isfile(path):
            return                       # nothing instrumented yet
        state = tel.replay(path)
        if not state["active"]:
            return
        if state["corrupt_lines"]:
            print(f"[TELEMETRY WARN] {len(state['corrupt_lines'])} corrupt "
                  f"telemetry line(s) skipped", file=sys.stderr)

        rows_by_id: Dict[str, dict] = {}
        with open(out_path, "r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                for key in ("client_order_id", "entry_order_id"):
                    val = (row.get(key) or "").strip()
                    if val:
                        rows_by_id.setdefault(val, row)

        for coid, episode in list(state["active"].items()):
            row = rows_by_id.get(coid) or rows_by_id.get(
                str(episode.get("entry_order_id") or ""))
            if row is None:
                continue                 # still open - not an error
            tel.safe_emit(path, tel.build_closure_record(
                client_order_id=coid,
                entry_order_id=episode.get("entry_order_id"),
                episode=episode,
                exit_order_id=(row.get("exit_order_id") or "").strip() or None,
                exit_timestamp=row.get("closed_at"),
                exit_reason=row.get("exit_reason"),
                exit_fill=row.get("exit_price"),
                sl=row.get("sl_price"),
                tp=row.get("tp_price"),
                qty=row.get("qty"),
                realized_pnl=row.get("realized_pnl"),
                realized_r=row.get("r_multiple"),
                opened_at=row.get("opened_at"),
            ), warn=lambda m: print(m, file=sys.stderr))
    except Exception as e:  # noqa: BLE001 - observational
        print(f"[TELEMETRY WARN] closure reconciliation failed: "
              f"{type(e).__name__}", file=sys.stderr)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Export closed trades to CSV (append-only)")
    p.add_argument("--days", type=int, default=14,
                   help="how many days of history to scan (default 14)")
    p.add_argument("--out", default="closed_trades.csv",
                   help="output CSV path (default closed_trades.csv)")
    p.add_argument("--paper", action="store_true", default=True,
                   help="use paper account (default)")
    p.add_argument("--live", action="store_true",
                   help="use live account (overrides --paper)")
    p.add_argument("--journal-glob", default="execution_journal_*.csv",
                   help="glob for setup_rank / sl / tp join")
    p.add_argument("--symbol", default=None,
                   help="optional: only export this symbol")
    p.add_argument("--exec-journal", default=EXEC_JOURNAL_DEFAULT,
                   help="execution journal to append BRACKET_EXIT_RECONCILED "
                        "events to (default: %(default)s). Pass an empty "
                        "string to disable.")
    args = p.parse_args(argv)

    paper = not args.live
    after = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=args.days)

    client = _get_trading_client(paper=paper)

    print(f"[export] fetching CLOSED orders since {_iso(after)} (paper={paper})")
    closed_orders = _fetch_closed_orders(client, after=after)
    print(f"[export] fetched {len(closed_orders)} closed orders")

    print(f"[export] fetching OPEN orders to detect exit_pending")
    open_orders = _fetch_open_orders(client)
    open_orders_by_symbol: Dict[str, list] = {}
    for o in open_orders:
        sym = getattr(o, "symbol", "") or ""
        if sym:
            open_orders_by_symbol.setdefault(sym, []).append(o)
    print(f"[export] {len(open_orders)} open orders across "
          f"{len(open_orders_by_symbol)} symbols")

    journal_lookup = _build_journal_lookup(args.journal_glob)
    if journal_lookup:
        print(f"[export] indexed {len(journal_lookup)} journal rows for "
              f"setup_rank / atr_at_signal / sl / tp join")

    _migrate_schema_if_needed(args.out)
    seen_keys = _read_existing_keys(args.out)
    print(f"[export] {len(seen_keys)} entries already present in {args.out}")

    journal_path = (args.exec_journal or "").strip() or None

    skip = _Skip()
    new_rows = _reconcile(
        closed_orders=closed_orders,
        open_orders_by_symbol=open_orders_by_symbol,
        journal_lookup=journal_lookup,
        seen_keys=seen_keys,
        only_symbol=args.symbol,
        skip=skip,
        journal_path=journal_path,
    )

    new_rows.sort(key=lambda r: r.get("opened_at") or "")

    if new_rows:
        _append_rows(args.out, new_rows)

    # ---- Prospective telemetry closure (OBSERVATIONAL ONLY) --------------
    # Runs only AFTER the authoritative CSV append returned without raising.
    # Fully bounded: it cannot alter a CSV row, the exit code, or any
    # subsequent processing.
    _finalize_telemetry_closures(args.out)

    print(
        f"[export] appended {len(new_rows)} new closed trades to {args.out}\n"
        f"[export] skipped: "
        f"exit_pending={skip.exit_pending} "
        f"no_matching_entry={skip.no_matching_entry} "
        f"no_filled_exit={skip.no_filled_exit} "
        f"already_in_csv={skip.already_in_csv} "
        f"missing_setup_join={skip.missing_setup_join}"
    )
    if journal_path:
        print(
            f"[export] BRACKET_EXIT_RECONCILED events appended to "
            f"{journal_path}: {skip.bracket_exit_events_written}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
