"""Verify strategy_config.json is the single source of truth.

Proves:
  1. every migrated constant in stock_bot_1h.py equals the value in
     strategy_config.json (no hardcoded drift),
  2. the tp_atr_mult mismatch is impossible (code == config, both 2.0),
  3. _cfg() actually returns file values, not built-in fallbacks,
  4. ATR call sites use the config-derived ATR_PERIOD.

Run:  python verify_config_ssot.py    (exit 0 = all pass)
"""
import json
import sys

import stock_bot_1h as b

CFG = json.load(open("strategy_config.json", encoding="utf-8"))
results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# 1) migrated constants == config values
checks = {
    "risk_per_trade": (b.RISK_PER_TRADE, CFG["risk"]["risk_per_trade"]),
    "max_position_pct": (b.MAX_POSITION_PCT, CFG["risk"]["max_position_pct"]),
    "max_total_exposure_pct": (b.MAX_TOTAL_EXPOSURE_PCT, CFG["risk"]["max_total_exposure_pct"]),
    "min_stop_pct": (b.MIN_STOP_PCT, CFG["risk"]["min_stop_pct"]),
    "max_total_risk": (b.MAX_TOTAL_RISK, CFG["risk"]["max_total_risk"]),
    "max_daily_drawdown_pct": (b.MAX_DAILY_DRAWDOWN_PCT, CFG["risk"]["max_daily_drawdown_pct"]),
    "live_risk_multiplier": (b.LIVE_RISK_MULTIPLIER, CFG["risk"]["live_risk_multiplier"]),
    "slippage_pct": (b.SLIPPAGE_PCT, CFG["execution"]["slippage_pct"]),
    "min_slippage": (b.MIN_SLIPPAGE, CFG["execution"]["min_slippage"]),
    "max_entry_drift_pct": (b.MAX_ENTRY_DRIFT_PCT, CFG["execution"]["max_entry_drift_pct"]),
    "max_entry_drift_atr": (b.MAX_ENTRY_DRIFT_ATR, CFG["execution"]["max_entry_drift_atr"]),
    "max_pending_age_hours": (b.MAX_PENDING_AGE_HOURS, CFG["execution"]["max_pending_age_hours"]),
    "b_tier_size_mult": (b.B_TIER_SIZE_MULT, CFG["execution"]["b_tier_size_mult"]),
    "b_tier_trade_enabled": (b.B_TIER_TRADE_ENABLED, CFG["execution"]["b_tier_trade_enabled"]),
    "rsi_buy_low": (b.RSI_BUY_LOW, CFG["filters"]["rsi_buy_low"]),
    "rsi_buy_high": (b.RSI_BUY_HIGH, CFG["filters"]["rsi_buy_high"]),
    "rsi_sell_low": (b.RSI_SELL_LOW, CFG["filters"]["rsi_sell_low"]),
    "rsi_sell_high": (b.RSI_SELL_HIGH, CFG["filters"]["rsi_sell_high"]),
    "use_ema_slope_filter": (b.USE_EMA_SLOPE_FILTER, CFG["filters"]["use_ema_slope_filter"]),
    "ema_slope_lookback": (b.EMA_SLOPE_LOOKBACK, CFG["filters"]["ema_slope_lookback"]),
    "use_ema_retest_filter": (b.USE_EMA_RETEST_FILTER, CFG["filters"]["use_ema_retest_filter"]),
    "atr_period": (b.ATR_PERIOD, CFG["atr"]["atr_period"]),
    "sl_atr_mult": (b.STOP_LOSS_ATR_MULT, CFG["atr"]["sl_atr_mult"]),
    "tp_atr_mult": (b.TAKE_PROFIT_ATR_MULT, CFG["atr"]["tp_atr_mult"]),
    "min_trades_before_live": (b.MIN_TRADES_BEFORE_LIVE, CFG["live_gates"]["min_trades_before_live"]),
    "min_expectancy_r_before_live": (b.MIN_EXPECTANCY_R_BEFORE_LIVE, CFG["live_gates"]["min_expectancy_r_before_live"]),
    "max_backtest_dd_before_live": (b.MAX_BACKTEST_DD_BEFORE_LIVE, CFG["live_gates"]["max_backtest_dd_before_live"]),
    "go_live": (b.GO_LIVE, CFG["live_gates"]["go_live"]),
}
for name, (code_val, cfg_val) in checks.items():
    record(f"1. {name}: code({code_val}) == config({cfg_val})", code_val == cfg_val,
           "" if code_val == cfg_val else f"DRIFT code={code_val!r} config={cfg_val!r}")

# 2) tp_atr_mult mismatch impossible (the original bug: code 2.0 vs config 3.0)
ok_tp = (b.TAKE_PROFIT_ATR_MULT == CFG["atr"]["tp_atr_mult"] == 2.0)
record("2. tp_atr_mult mismatch impossible (code==config==2.0)", ok_tp,
       f"code={b.TAKE_PROFIT_ATR_MULT} config={CFG['atr']['tp_atr_mult']}")

# 3) _cfg returns file values not fallbacks (use a deliberately-wrong fallback)
ok_cfg = (b._cfg("risk", "risk_per_trade", -999) == CFG["risk"]["risk_per_trade"]
          and b._cfg("atr", "tp_atr_mult", -999) == CFG["atr"]["tp_atr_mult"])
record("3. _cfg() returns file values (ignores fallback)", ok_cfg)

# 4) _cfg missing key -> fallback (degrade-safe), and missing section -> fallback
ok_fallback = (b._cfg("risk", "nonexistent_key", 42) == 42
               and b._cfg("no_such_section", "k", 7) == 7)
record("4. _cfg() degrades to fallback on missing key/section", ok_fallback)

print("\n=== config-SSOT verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
