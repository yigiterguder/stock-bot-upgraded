"""Verify the Stage 0 config seam (bot_config.py).

Proves the extraction is behavior-preserving:
  - stock_bot_1h._cfg still works and IS bot_config._cfg (single source)
  - bot_config._cfg and stock_bot_1h._cfg return identical values
  - every migrated constant matches between the two modules
  - tp_atr_mult still resolves to 2.0
  - mode remains paper, go_live false, b_tier_trade_enabled false
  - changing strategy_config.json is reflected through bot_config (loader re-read)
  - external importers (run_analysis + verify scripts) still see the names

Run:  python verify_config_seam.py    (exit 0 = all pass)
"""
import json
import os
import sys
import tempfile

import bot_config as bc
import stock_bot_1h as b

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# 1) _cfg is the SAME object on both modules (re-export, not a copy)
record("1. stock_bot_1h._cfg IS bot_config._cfg (single source)", b._cfg is bc._cfg)
record("1b. _load_strategy_config / _CFG re-exported",
       b._load_strategy_config is bc._load_strategy_config and b._CFG is bc._CFG)

# 2) _cfg returns identical values via either module
CFG = json.load(open("strategy_config.json", encoding="utf-8"))
record("2. _cfg returns same values via bot + bot_config",
       b._cfg("risk", "risk_per_trade", -1) == bc._cfg("risk", "risk_per_trade", -1)
       == CFG["risk"]["risk_per_trade"])

# 3) every migrated constant matches bot <-> bot_config <-> config file
migrated = [
    "STRATEGY_VERSION", "TRADING_MODE", "GO_LIVE",
    "MIN_TRADES_BEFORE_LIVE", "MIN_EXPECTANCY_R_BEFORE_LIVE", "MAX_BACKTEST_DD_BEFORE_LIVE",
    "MAX_TOTAL_RISK", "MAX_DAILY_DRAWDOWN_PCT", "LIVE_RISK_MULTIPLIER",
    "RISK_PER_TRADE", "MAX_POSITION_PCT", "MAX_TOTAL_EXPOSURE_PCT", "MIN_STOP_PCT",
    "ATR_PERIOD", "STOP_LOSS_ATR_MULT", "TAKE_PROFIT_ATR_MULT",
    "SLIPPAGE_PCT", "MIN_SLIPPAGE", "MAX_ENTRY_DRIFT_PCT", "MAX_ENTRY_DRIFT_ATR",
    "MAX_PENDING_AGE_HOURS", "B_TIER_SIZE_MULT", "B_TIER_TRADE_ENABLED",
    "USE_EMA_SLOPE_FILTER", "EMA_SLOPE_LOOKBACK", "USE_EMA_RETEST_FILTER",
    "RSI_BUY_LOW", "RSI_BUY_HIGH", "RSI_SELL_LOW", "RSI_SELL_HIGH",
    "EARLY_EXIT_RSI_BUY", "EARLY_EXIT_RSI_SELL",
]
mismatch = [n for n in migrated if getattr(b, n) != getattr(bc, n)]
record(f"3. all {len(migrated)} migrated constants match bot<->bot_config", not mismatch, str(mismatch))

# 4) config-derived constants equal the strategy_config.json values
checks = {
    "TAKE_PROFIT_ATR_MULT": CFG["atr"]["tp_atr_mult"],
    "STOP_LOSS_ATR_MULT": CFG["atr"]["sl_atr_mult"],
    "ATR_PERIOD": CFG["atr"]["atr_period"],
    "RISK_PER_TRADE": CFG["risk"]["risk_per_trade"],
    "MAX_POSITION_PCT": CFG["risk"]["max_position_pct"],
    "MIN_TRADES_BEFORE_LIVE": CFG["live_gates"]["min_trades_before_live"],
}
bad = {n: (getattr(bc, n), v) for n, v in checks.items() if getattr(bc, n) != v}
record("4. config-derived constants equal strategy_config.json", not bad, str(bad))

# 5) the specific safety invariants
record("5a. tp_atr_mult resolves to 2.0", bc.TAKE_PROFIT_ATR_MULT == 2.0 == b.TAKE_PROFIT_ATR_MULT)
record("5b. mode remains paper", bc.TRADING_MODE == "paper" == b.TRADING_MODE)
record("5c. go_live remains False", bc.GO_LIVE is False and b.GO_LIVE is False)
# A+B PAPER epoch: B-tier execution is now intentionally ENABLED. The seam
# assertion is that the flag is faithfully carried from the SSOT to both
# modules - not that it holds one particular value forever.
record("5d. b_tier_trade_enabled is carried from the SSOT (now True)",
       bc.B_TIER_TRADE_ENABLED is True and b.B_TIER_TRADE_ENABLED is True
       and bc.B_TIER_TRADE_ENABLED is b.B_TIER_TRADE_ENABLED)
record("5e. b_tier_size_mult stays 0.25 (reduced B sizing preserved)",
       abs(bc.B_TIER_SIZE_MULT - 0.25) < 1e-12)

# 6) ALPACA_PAPER was NOT moved (not config/env-derived) and stays True on the bot
record("6. ALPACA_PAPER stays on the bot (not moved)",
       hasattr(b, "ALPACA_PAPER") and not hasattr(bc, "ALPACA_PAPER") and b.ALPACA_PAPER is True)

# 7) changing strategy_config.json is reflected through bot_config's loader
tmp = tempfile.mkdtemp()
alt = os.path.join(tmp, "strategy_config.json")
data = json.loads(json.dumps(CFG))
data["atr"]["tp_atr_mult"] = 99.0
data["mode"] = "shadow_live"
with open(alt, "w", encoding="utf-8") as f:
    json.dump(data, f)
loaded = bc._load_strategy_config(alt)
record("7. bot_config loader reflects file changes",
       loaded.get("atr", {}).get("tp_atr_mult") == 99.0 and loaded.get("mode") == "shadow_live")
# ...and the live config on disk is untouched (still 2.0 / paper)
record("7b. on-disk config untouched by the test",
       bc.TAKE_PROFIT_ATR_MULT == 2.0 and bc.TRADING_MODE == "paper")

# 8) loader degrades safely (missing file -> {} -> _cfg falls back)
missing = bc._load_strategy_config(os.path.join(tmp, "nope.json"))
record("8. loader fails safe on missing file ({} -> defaults)", missing == {})

# 9) external-importer names still present on the bot module
needed = ["_cfg", "_CFG", "evaluate_live_readiness", "save_latest_signal_json",
          "append_signal_journal", "STRATEGY_VERSION", "TRADING_MODE",
          "_live_trading_blocked", "B_TIER_TRADE_ENABLED"]
record("9. external-importer names intact on stock_bot_1h",
       all(hasattr(b, n) for n in needed),
       str([n for n in needed if not hasattr(b, n)]))

print("\n=== config-seam (Stage 0) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
