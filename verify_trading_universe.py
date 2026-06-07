"""Verify the trading-universe SOURCE OF TRUTH is strategy_config.json.

Proves the hardcoded BATCH_SYMBOLS lists are gone as decision authorities and
that entry/watch/disabled/managed are derived (fail-closed) from config:

  1) a watch_symbols entry (GOOGL) is never an entry candidate -> never queues
     or submits a NEW order (it is only ever evaluated/logged, and managed for
     safety if it carries broker/pending state).
  2) a trade_symbols entry is only an ELIGIBLE candidate; it can queue only if
     the readiness / rank / risk gates also pass (eligibility != permission).
  3) disabled_symbols are skipped for new entries but ARE managed when the
     broker still holds a position/order for them.
  4) absent symbols (in no list) fail closed: never entry/watch, only managed
     if real broker/pending state exists.

These all run purely (live_gates is broker-free); stock_bot_1h is imported only
to confirm it re-exports + uses the same config authority (no hardcoded list).

Run:  python verify_trading_universe.py    (exit 0 = all pass)
"""
import sys

import live_gates as lg
import stock_bot_1h as b

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# The live loop gates BOTH the pending-fill and the new-queue paths on the
# single predicate `is_entry_symbol = symbol in entry_symbols` (stock_bot_1h.py
# ~5850 and ~5979). So "can this symbol queue/submit a new order?" reduces
# EXACTLY to membership in the resolved entry_symbols set.
def can_queue_new_order(symbol, cfg, **broker_state):
    u = lg.managed_universe(cfg, **broker_state)
    return symbol.upper() in set(u["entry_symbols"])


# ---- property 1: watch_symbols (GOOGL) never queues/submits a new order ----
cfg1 = {"symbols": {"trade_symbols": ["AAPL", "MSFT"], "watch_symbols": ["GOOGL"],
                    "disabled_symbols": []}}
u1 = lg.managed_universe(cfg1)
record("1a. GOOGL classified watch (not trade)", lg.symbol_trade_status("GOOGL", cfg1) == "watch")
record("1b. GOOGL not tradable", lg.symbol_is_tradable("GOOGL", cfg1) is False)
record("1c. GOOGL in watch_symbols", "GOOGL" in u1["watch_symbols"])
record("1d. GOOGL NOT in entry_symbols", "GOOGL" not in u1["entry_symbols"])
record("1e. GOOGL cannot queue a new order (gate predicate False)",
       can_queue_new_order("GOOGL", cfg1) is False)
# even with a queued/broker state, GOOGL is MANAGED (safety) but still not entry
u1p = lg.managed_universe(cfg1, pending_orders=["GOOGL"], broker_positions=["GOOGL"])
record("1f. GOOGL managed when it has broker/pending state",
       "GOOGL" in u1p["managed_symbols"])
record("1g. GOOGL still NOT entry-eligible despite broker/pending state",
       "GOOGL" not in u1p["entry_symbols"]
       and can_queue_new_order("GOOGL", cfg1, pending_orders=["GOOGL"]) is False)
# live config parity: GOOGL really is watch-only in the shipped config
record("1h. live config: GOOGL is watch-only, not in trade",
       "GOOGL" in b.WATCH_SYMBOLS and "GOOGL" not in b.TRADE_SYMBOLS)

# ---- property 2: trade_symbols queue ONLY if readiness/rank/risk gates pass ----
cfg2 = {
    "symbols": {"trade_symbols": ["AAPL"], "watch_symbols": [], "disabled_symbols": []},
    "per_symbol_gates": {"min_trades": 30, "min_expectancy_r": 0.0,
                         "min_profit_factor": 1.0, "max_consecutive_losses": 5,
                         "max_drawdown_pct": 10.0},
    "execution": {"b_tier_trade_enabled": False},
}
record("2a. AAPL is entry-ELIGIBLE (in entry_symbols)", can_queue_new_order("AAPL", cfg2) is True)
# eligibility != permission: per-symbol readiness still gates it.
no_data = lg.evaluate_symbol_readiness(None, "AAPL", cfg2)        # no closed trades
record("2b. eligible AAPL still BLOCKED by readiness when no data (fail-closed)",
       lg.all_ok(no_data) is False)
good = {"trades": 50, "expectancy_r": 0.4, "profit_factor": 1.6,
        "max_consecutive_losses": 2, "max_drawdown_pct": 4.0}
record("2c. AAPL readiness PASSES only with sufficient positive metrics",
       lg.all_ok(lg.evaluate_symbol_readiness(good, "AAPL", cfg2)) is True)
weak = dict(good, expectancy_r=-0.2)
record("2d. AAPL readiness FAILS on negative expectancy (risk gate holds)",
       lg.all_ok(lg.evaluate_symbol_readiness(weak, "AAPL", cfg2)) is False)
# rank gate: B-tier never permitted in paper mode even for a trade symbol
record("2e. B-tier rank not allowed in paper mode (rank gate)",
       lg.mode_policy("paper", cfg2)["b_tier_allowed"] is False)

# ---- property 3: disabled skipped for entry, managed if broker state ----
cfg3 = {"symbols": {"trade_symbols": ["AAPL"], "watch_symbols": [],
                    "disabled_symbols": ["XYZ"]}}
record("3a. XYZ classified disabled", lg.symbol_trade_status("XYZ", cfg3) == "disabled")
record("3b. XYZ cannot queue a new order", can_queue_new_order("XYZ", cfg3) is False)
u3_clean = lg.managed_universe(cfg3)
record("3c. XYZ NOT managed when it has no broker/pending state",
       "XYZ" not in u3_clean["managed_symbols"])
u3_pos = lg.managed_universe(cfg3, broker_positions=["XYZ"])
record("3d. XYZ IS managed when broker holds a position",
       "XYZ" in u3_pos["managed_symbols"] and "XYZ" not in u3_pos["entry_symbols"])
u3_ord = lg.managed_universe(cfg3, broker_orders=["XYZ"])
record("3e. XYZ IS managed when broker holds a working order (still no entry)",
       "XYZ" in u3_ord["managed_symbols"] and can_queue_new_order("XYZ", cfg3, broker_orders=["XYZ"]) is False)

# ---- property 4: absent symbols fail closed ----
cfg4 = {"symbols": {"trade_symbols": ["AAPL"], "watch_symbols": ["GOOGL"],
                    "disabled_symbols": []}}
record("4a. absent ZZZZ -> status 'disabled' (fail closed)",
       lg.symbol_trade_status("ZZZZ", cfg4) == "disabled")
record("4b. absent ZZZZ not tradable / not entry-eligible",
       lg.symbol_is_tradable("ZZZZ", cfg4) is False and can_queue_new_order("ZZZZ", cfg4) is False)
u4 = lg.managed_universe(cfg4)
record("4c. absent ZZZZ not in any config bucket",
       "ZZZZ" not in u4["entry_symbols"] and "ZZZZ" not in u4["watch_symbols"]
       and "ZZZZ" not in u4["disabled_symbols"])
u4b = lg.managed_universe(cfg4, broker_orders=["ZZZZ"])
record("4d. absent ZZZZ managed ONLY via real broker state (safety), never entry",
       "ZZZZ" in u4b["managed_symbols"] and "ZZZZ" not in u4b["entry_symbols"])
# whole-config fail-closed: missing / empty / malformed symbols -> no entries
record("4e. missing symbols{} -> empty entry universe (no entries)",
       lg.managed_universe({})["entry_symbols"] == [])
record("4f. empty trade_symbols -> empty entry universe",
       lg.managed_universe({"symbols": {"trade_symbols": []}})["entry_symbols"] == [])
record("4g. malformed symbols (non-list) -> fail closed to empty",
       lg.resolve_universe({"symbols": {"trade_symbols": "AAPL"}})["trade"] == [])
# a symbol listed in two buckets can never be upgraded into trade (precedence)
both = lg.resolve_universe({"symbols": {"trade_symbols": ["AAPL"], "watch_symbols": ["AAPL"]}})
record("4h. trade-and-watch overlap -> watch wins (never trade-eligible)",
       "AAPL" in both["watch"] and "AAPL" not in both["trade"])

# ---- authority parity: the bot uses the config resolver, not a hardcoded list ----
record("5a. BATCH_SYMBOLS removed from bot (no hardcoded authority)",
       not hasattr(b, "BATCH_SYMBOLS"))
live_u = lg.resolve_universe(b._CFG)
record("5b. bot TRADE_SYMBOLS == live_gates.resolve_universe(config).trade",
       list(b.TRADE_SYMBOLS) == live_u["trade"])
record("5c. bot WATCH_SYMBOLS == resolver watch",
       list(b.WATCH_SYMBOLS) == live_u["watch"])
record("5d. bot DISABLED_SYMBOLS == resolver disabled",
       list(b.DISABLED_SYMBOLS) == live_u["disabled"])
record("5e. CONFIGURED_SYMBOLS (backtest default) == trade union watch",
       set(b.CONFIGURED_SYMBOLS) == set(b.TRADE_SYMBOLS) | set(b.WATCH_SYMBOLS))

print("\n=== trading-universe source-of-truth verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
