"""Load trades and rejections from the bot's journals.

Schema for `closed_trades.csv` (produced by `export_closed_trades.py`):
    opened_at, closed_at, symbol, direction, setup_rank, qty,
    entry_price, exit_price, sl_price, tp_price, exit_reason,
    realized_pnl, atr_at_signal, hour_of_day, client_order_id

`exit_reason` values: take_profit | stop_loss | manual | unknown
`direction`          : BUY | SELL (matches the bot's convention)

Schema for `execution_journal_<version>.csv` (already written by the bot):
    timestamp, strategy_version, event_type, symbol, direction, status,
    qty, entry, sl, tp, risk_pct, risk_amount, notional, reason,
    client_order_id, alpaca_order_id

Without closed_trades.csv the analyzer can still work on rejection data, but
expectancy/win-rate/profit-factor breakdowns require closed trades.
"""
from __future__ import annotations

import csv
import datetime
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class Rejection:
    timestamp: str
    symbol: str
    direction: str
    status: str
    reason: str

    @property
    def dt(self) -> Optional[datetime.datetime]:
        return _parse_iso(self.timestamp)


@dataclass
class Trade:
    opened_at: str
    closed_at: str
    symbol: str
    direction: str            # "BUY" | "SELL"
    setup_rank: str           # "A" | "B" | ""
    qty: float
    entry_price: float
    exit_price: float
    sl_price: Optional[float]
    tp_price: Optional[float]
    exit_reason: str          # take_profit | stop_loss | manual | unknown
    realized_pnl: float
    atr_at_signal: Optional[float]
    hour_of_day: Optional[int]
    client_order_id: str
    # ---- Stage 4A entry-time setup metadata (instrumentation only) ----
    # Default "" so legacy closed_trades.csv rows without these columns still
    # load. Populated from the CSV when present; never affects R / readiness.
    setup_type: str = ""
    signal_reason: str = ""
    trend_regime: str = ""
    price_vs_ema50: str = ""
    rsi_state: str = ""
    atr_regime: str = ""
    session_bucket: str = ""
    data_source: str = ""
    signal_bar_time: str = ""
    signal_bar_close_time: str = ""
    # ---- strategy epoch (prospective only) ----
    # Default "" so every historical closed_trades.csv - including files
    # written before the column existed - still loads. A blank epoch matches
    # NO epoch, so pre-epoch trades are excluded from current-epoch readiness
    # fail-closed rather than being absorbed into it.
    strategy_epoch_id: str = ""

    @property
    def opened_dt(self) -> Optional[datetime.datetime]:
        return _parse_iso(self.opened_at)

    @property
    def closed_dt(self) -> Optional[datetime.datetime]:
        return _parse_iso(self.closed_at)

    @property
    def is_win(self) -> Optional[bool]:
        if self.realized_pnl == 0:
            return None
        return self.realized_pnl > 0

    @property
    def hour_bucket(self) -> str:
        if self.hour_of_day is not None:
            return f"{int(self.hour_of_day):02d}"
        dt = self.opened_dt
        return f"{dt.hour:02d}" if dt else "?"

    @property
    def r_multiple(self) -> Optional[float]:
        """Realized PnL expressed in initial-risk units (R)."""
        if self.sl_price is None or self.qty <= 0:
            return None
        if self.direction == "BUY":
            risk_per_unit = self.entry_price - self.sl_price
        elif self.direction == "SELL":
            risk_per_unit = self.sl_price - self.entry_price
        else:
            return None
        risk_dollars = risk_per_unit * self.qty
        if risk_dollars <= 0:
            return None
        return self.realized_pnl / risk_dollars


def load_trades(closed_csv_path: str) -> List[Trade]:
    rows = _read_csv(closed_csv_path)
    out: List[Trade] = []
    for r in rows:
        try:
            out.append(Trade(
                opened_at=r.get("opened_at") or "",
                closed_at=r.get("closed_at") or "",
                symbol=(r.get("symbol") or "").upper(),
                direction=(r.get("direction") or "").upper(),
                setup_rank=(r.get("setup_rank") or "").upper(),
                qty=_to_float(r.get("qty"), 0.0),
                entry_price=_to_float(r.get("entry_price"), 0.0),
                exit_price=_to_float(r.get("exit_price"), 0.0),
                sl_price=_to_float_or_none(r.get("sl_price")),
                tp_price=_to_float_or_none(r.get("tp_price")),
                exit_reason=(r.get("exit_reason") or "").lower(),
                realized_pnl=_to_float(r.get("realized_pnl"), 0.0),
                atr_at_signal=_to_float_or_none(r.get("atr_at_signal")),
                hour_of_day=_to_int_or_none(r.get("hour_of_day")),
                client_order_id=r.get("client_order_id") or "",
                setup_type=(r.get("setup_type") or "").strip(),
                signal_reason=(r.get("signal_reason") or "").strip(),
                trend_regime=(r.get("trend_regime") or "").strip(),
                price_vs_ema50=(r.get("price_vs_ema50") or "").strip(),
                rsi_state=(r.get("rsi_state") or "").strip(),
                atr_regime=(r.get("atr_regime") or "").strip(),
                session_bucket=(r.get("session_bucket") or "").strip(),
                data_source=(r.get("data_source") or "").strip(),
                signal_bar_time=(r.get("signal_bar_time") or "").strip(),
                signal_bar_close_time=(r.get("signal_bar_close_time") or "").strip(),
                strategy_epoch_id=(r.get("strategy_epoch_id") or "").strip(),
            ))
        except Exception:
            continue
    return out


def load_rejections(journal_csv_path: str) -> List[Rejection]:
    rows = _read_csv(journal_csv_path)
    out: List[Rejection] = []
    for r in rows:
        event = (r.get("event_type", "") or "").upper()
        status = (r.get("status", "") or "").lower()
        if event != "ORDER_BLOCKED" and not status.startswith("rejected"):
            continue
        out.append(Rejection(
            timestamp=r.get("timestamp", "") or "",
            symbol=r.get("symbol", "") or "",
            direction=(r.get("direction", "") or "").upper(),
            status=status,
            reason=r.get("reason", "") or "",
        ))
    return out


def load_submissions(journal_csv_path: str) -> List[dict]:
    rows = _read_csv(journal_csv_path)
    return [
        r for r in rows
        if (r.get("event_type", "") or "").upper() == "ORDER_SUBMITTED"
    ]


# Fields we promise to surface in load_execution_events output. Anything
# not present in the row CSV is filled with "" so downstream code can rely
# on the keys without having to .get() everywhere.
EXECUTION_EVENT_FIELDS = (
    "timestamp",
    "event_type",
    "symbol",
    "direction",
    "status",
    "qty",
    "entry",
    "sl",
    "tp",
    "risk_pct",
    "risk_amount",
    "notional",
    "reason",
    "client_order_id",
    "alpaca_order_id",
    "setup_rank",
)


def load_execution_events(journal_csv_path: str) -> List[dict]:
    """Load every row from execution_journal_*.csv as a normalized dict.

    Robustness guarantees:
      - missing file or unreadable file -> []
      - empty file (header only / no rows) -> []
      - rows missing columns are filled with "" rather than dropped
      - rows that raise during normalization are skipped silently
      - event_type and symbol are uppercased; direction is uppercased

    The output is intentionally a list of plain dicts (not a dataclass)
    because consumers need to iterate quickly across heterogeneous event
    types, not project a fixed schema.
    """
    if not journal_csv_path:
        return []

    rows = _read_csv(journal_csv_path)
    if not rows:
        return []

    out: List[dict] = []
    for r in rows:
        try:
            event = {f: (r.get(f) or "") for f in EXECUTION_EVENT_FIELDS}
            event["event_type"] = event["event_type"].upper()
            event["symbol"] = event["symbol"].upper()
            event["direction"] = event["direction"].upper()
            event["status"] = event["status"].lower() if event["status"] else ""
            event["setup_rank"] = event["setup_rank"].upper() if event["setup_rank"] else ""

            if not event["event_type"]:
                # Rows without an event_type are unusable here; skip.
                continue

            out.append(event)
        except Exception:
            continue

    return out


# ---- helpers -----------------------------------------------------------

def _read_csv(path: str) -> List[dict]:
    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []
    except Exception as e:
        print(f"[trade_loader] failed to read {path}: {type(e).__name__}:{e}")
        return []


def _to_float(v, default: float) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _to_float_or_none(v) -> Optional[float]:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_int_or_none(v) -> Optional[int]:
    try:
        if v is None or v == "":
            return None
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _parse_iso(s: str) -> Optional[datetime.datetime]:
    if not s:
        return None
    try:
        s2 = s.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except ValueError:
        return None
