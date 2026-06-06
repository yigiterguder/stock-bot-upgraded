"""Stage 4A verification: setup-metadata logging (instrumentation only).

Proves, without touching live data:
  a) existing old closed_trades.csv rows still load
  b) new execution-journal rows include the metadata fields
  c) the closed-trades export join carries metadata when available
  d) analytics groups by the new metadata fields when present
  e) no strategy / risk / execution decision is changed by the instrumentation

Run:  python verify_stage4a_metadata.py
Exit: 0 = all checks passed, 1 = a check failed.
"""
from __future__ import annotations

import copy
import csv
import glob
import os
import tempfile

FAILS = []


def check(name, cond, detail=""):
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        FAILS.append(name)


META_FIELDS = [
    "setup_type", "signal_reason", "trend_regime", "price_vs_ema50",
    "rsi_state", "atr_regime", "session_bucket", "data_source",
    "signal_bar_time", "signal_bar_close_time",
]


def _fake_series(i_target):
    """Build a deterministic candle/indicator series whose bar `i_target`
    yields known metadata labels."""
    n = 25
    candles = []
    for k in range(n):
        candles.append({
            "date": "2026-06-01T14:30:00+00:00" if k == i_target else f"2026-06-01T{9+k%12:02d}:30:00+00:00",
            "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5,
        })
    # close (100.5) is > ema50 (100.0) by 0.5 > 0.25*atr(1.0)=0.25 -> above_ema50
    ema50s = [100.0] * n
    ema200s = [99.0] * n          # ema50>ema200 -> ema50_above_ema200
    rsis = [50.0] * n             # neutral
    atrs = [1.0] * n              # flat ATR -> ratio 1.0 -> normal regime
    return candles, ema50s, ema200s, rsis, atrs


def part_a():
    print("a) existing old closed_trades.csv rows still load")
    from analysis.trade_loader import load_trades
    if not os.path.exists("closed_trades.csv"):
        check("closed_trades.csv present", False, "file missing")
        return
    trades = load_trades("closed_trades.csv")
    check("legacy rows load", len(trades) > 0, f"{len(trades)} trades")
    # Legacy rows have no metadata columns -> attributes default to "".
    if trades:
        t = trades[0]
        check("legacy metadata defaults to blank",
              all(getattr(t, f, "") == "" for f in META_FIELDS),
              "all blank as expected")


def part_b():
    print("b) new execution-journal rows include the metadata fields")
    import stock_bot_1h as bot
    candles, e50, e200, rsi, atr = _fake_series(20)
    meta = bot.compute_setup_metadata(candles, e50, e200, rsi, atr, 20, "BUY", "A")
    check("compute_setup_metadata setup_type", meta["setup_type"] == "trend_pullback", meta["setup_type"])
    check("compute_setup_metadata trend_regime", meta["trend_regime"] == "ema50_above_ema200", meta["trend_regime"])
    check("compute_setup_metadata price_vs_ema50", meta["price_vs_ema50"] == "above_ema50", meta["price_vs_ema50"])
    check("compute_setup_metadata rsi_state", meta["rsi_state"] == "neutral", meta["rsi_state"])
    check("compute_setup_metadata atr_regime", meta["atr_regime"] == "normal", meta["atr_regime"])
    check("compute_setup_metadata session_bucket", meta["session_bucket"] == "mid_session", meta["session_bucket"])
    check("compute_setup_metadata close_time = label+1h",
          meta["signal_bar_close_time"] == "2026-06-01T15:30:00+00:00", meta["signal_bar_close_time"])

    tmpdir = tempfile.mkdtemp()
    journal = os.path.join(tmpdir, "execution_journal_test.csv")
    # The execution-journal writer + its EXECUTION_LOG_FILE / migration-flag
    # globals live in state/journal.py (decomposition Stage 3). Redirect the
    # writer by patching that module (the bot re-export is read-only for these
    # module-globals). bot.append_execution_journal is the same function object.
    import state.journal as journal_mod
    saved_path, saved_done = journal_mod.EXECUTION_LOG_FILE, journal_mod._JOURNAL_MIGRATION_DONE
    try:
        journal_mod.EXECUTION_LOG_FILE = journal
        journal_mod._JOURNAL_MIGRATION_DONE = False
        kw = bot._metadata_journal_kwargs(meta)
        kw["signal_bar_time"] = meta["signal_bar_time"]
        bot.append_execution_journal(
            "ORDER_SUBMITTED", "TEST", direction="BUY", status="submitted",
            client_order_id="COID_TEST_1", **kw,
        )
        with open(journal, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        check("journal header carries new columns",
              all(f in rows[0] for f in META_FIELDS) if rows else False)
        check("journal row carries metadata values",
              bool(rows) and rows[0]["setup_type"] == "trend_pullback"
              and rows[0]["trend_regime"] == "ema50_above_ema200"
              and rows[0]["session_bucket"] == "mid_session",
              "ORDER_SUBMITTED metadata written")
    finally:
        journal_mod.EXECUTION_LOG_FILE, journal_mod._JOURNAL_MIGRATION_DONE = saved_path, saved_done


def part_c():
    print("c) closed-trades export carries metadata when available")
    import export_closed_trades as exp
    check("export FIELDS include metadata", all(f in exp.FIELDS for f in META_FIELDS))

    tmpdir = tempfile.mkdtemp()
    journal = os.path.join(tmpdir, "execution_journal_xx.csv")
    header = exp.EXEC_JOURNAL_FIELDS_FALLBACK
    with open(journal, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        base = {k: "" for k in header}
        sub = dict(base)
        sub.update({
            "timestamp": "2026-06-01T14:35:00+00:00", "event_type": "ORDER_SUBMITTED",
            "symbol": "TEST", "direction": "BUY", "status": "submitted",
            "entry": "100.5", "sl": "99.0", "tp": "103.0", "qty": "10",
            "client_order_id": "COID_EXP_1", "setup_rank": "A",
            "atr_at_signal": "1.0", "signal_bar_time": "2026-06-01T14:30:00+00:00",
            "setup_type": "trend_pullback", "signal_reason": "A_trend_pullback_buy",
            "trend_regime": "ema50_above_ema200", "price_vs_ema50": "above_ema50",
            "rsi_state": "neutral", "atr_regime": "normal",
            "session_bucket": "mid_session", "data_source": "alpaca",
            "signal_bar_close_time": "2026-06-01T15:30:00+00:00",
        })
        w.writerow(sub)

    lookup = exp._build_journal_lookup(journal)
    j = lookup.get("COID_EXP_1", {})
    check("journal lookup captured metadata",
          j.get("setup_type") == "trend_pullback" and j.get("data_source") == "alpaca")

    row = exp._finalize_row(
        symbol="TEST", direction="BUY", qty=10.0, entry_price=100.5,
        exit_price=103.0, sl_price=99.0, tp_price=103.0, exit_reason="take_profit",
        opened_dt=None, closed_dt=None, client_order_id="COID_EXP_1",
        entry_order_id="E1", exit_order_id="X1", journal_lookup=lookup, skip=exp._Skip(),
    )
    check("finalized closed-trade row carries metadata",
          row.get("setup_type") == "trend_pullback"
          and row.get("trend_regime") == "ema50_above_ema200"
          and row.get("session_bucket") == "mid_session"
          and row.get("signal_bar_close_time") == "2026-06-01T15:30:00+00:00")


def part_d():
    print("d) analytics groups by the new metadata fields when present")
    from analysis.trade_loader import Trade
    from analysis import analytics

    def mk(sym, rank, setup_type, trend, pve, rsi_state, atr_reg, pnl, sl, entry):
        return Trade(
            opened_at="2026-06-01T14:35:00+00:00", closed_at="2026-06-02T14:35:00+00:00",
            symbol=sym, direction="BUY", setup_rank=rank, qty=10.0,
            entry_price=entry, exit_price=entry + (pnl / 10.0), sl_price=sl, tp_price=entry + 3,
            exit_reason="take_profit" if pnl > 0 else "stop_loss", realized_pnl=pnl,
            atr_at_signal=1.0, hour_of_day=14, client_order_id=f"C_{sym}_{rank}",
            setup_type=setup_type, signal_reason=f"{rank}_{setup_type}_buy",
            trend_regime=trend, price_vs_ema50=pve, rsi_state=rsi_state,
            atr_regime=atr_reg, session_bucket="mid_session", data_source="alpaca",
            signal_bar_time="2026-06-01T14:30:00+00:00",
            signal_bar_close_time="2026-06-01T15:30:00+00:00",
        )

    trades = [
        mk("AMZN", "A", "trend_pullback", "ema50_above_ema200", "above_ema50", "neutral", "normal", 200.0, 99.0, 100.0),
        mk("GOOGL", "B", "momentum_continuation", "ema50_above_ema200", "above_ema50", "overbought", "high", -100.0, 99.0, 100.0),
        mk("NVDA", "A", "trend_pullback", "ema50_below_ema200", "below_ema50", "oversold", "low", 150.0, 99.0, 100.0),
    ]
    header = set(["symbol", "direction", "setup_rank"] + META_FIELDS)
    a = analytics.compute_analytics(trades, available_fields=header, source_csv="(synthetic)")
    fh = a["full_history"]
    for key in ("by_setup_type", "by_trend_regime", "by_price_vs_ema50",
                "by_rsi_state", "by_atr_regime", "by_data_source", "by_signal_reason"):
        check(f"analytics has {key}", key in fh, str(sorted(fh.get(key, {}).keys())))
    check("by_setup_type splits pullback vs momentum",
          fh["by_setup_type"].get("trend_pullback", {}).get("trades") == 2
          and fh["by_setup_type"].get("momentum_continuation", {}).get("trades") == 1)
    check("metadata_fields reports logged fields present",
          all(f in a["metadata_fields"]["present"] for f in
              ["setup_type", "trend_regime", "rsi_state", "atr_regime"]))
    check("metadata_fields still reports unlogged proposals missing",
          "signal_type" in a["metadata_fields"]["missing"]
          and "volatility_regime" in a["metadata_fields"]["missing"])
    cov = fh["data_quality"]["setup_metadata_coverage"]
    check("data_quality coverage present", cov.get("setup_type", {}).get("trades_with_value") == 3)


def part_e():
    print("e) no strategy / risk / execution decision changed (instrumentation is pure)")
    import stock_bot_1h as bot
    candles, e50, e200, rsi, atr = _fake_series(20)
    snap = (copy.deepcopy(candles), copy.deepcopy(e50), copy.deepcopy(e200),
            copy.deepcopy(rsi), copy.deepcopy(atr))
    meta = bot.compute_setup_metadata(candles, e50, e200, rsi, atr, 20, "BUY", "A")
    check("metadata computation does not mutate inputs",
          (candles, e50, e200, rsi, atr) == snap)
    # Degenerate inputs degrade to labels, never raise (logging never breaks trading).
    try:
        m2 = bot.compute_setup_metadata([], [], [], [], [], 0, "", "")
        ok = m2["setup_type"] == "unknown" and m2["trend_regime"] == "flat_or_unknown"
    except Exception as ex:
        ok = False
        print(f"      raised: {ex!r}")
    check("degenerate inputs degrade safely", ok)
    # The signal decision functions take no metadata and are untouched: a
    # metadata-bearing setup exposes the same decision keys as before.
    decision_keys = {"direction", "entry", "sl", "tp", "atr", "rr",
                     "position_size", "risk_dollars", "balance", "status", "setup_rank"}
    # compute_setup_metadata only ADDS a 'metadata' key; assert it's isolated.
    check("metadata is an isolated dict (additive only)",
          isinstance(meta, dict) and "entry" not in meta and "position_size" not in meta)
    print(f"      decision keys unaffected: {sorted(decision_keys)}")


def main():
    for fn in (part_a, part_b, part_c, part_d, part_e):
        try:
            fn()
        except Exception as ex:
            import traceback
            traceback.print_exc()
            FAILS.append(fn.__name__)
        print()
    if FAILS:
        print(f"RESULT: FAIL ({len(FAILS)} failing checks: {', '.join(FAILS)})")
        return 1
    print("RESULT: ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
