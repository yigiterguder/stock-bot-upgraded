"""Verify the live-trading gates, trading modes, and fail-closed behavior.

Covers (spec items 3, 5, 6, 9, 10):
  - trading mode parsing/permissions (paper/shadow_live/micro_live/live)
  - paper/shadow_live can never submit real orders
  - ALPACA_PAPER=False with a non-real-order mode fails closed
  - mode=live but GO_LIVE=False fails closed
  - per-symbol readiness blocks a bad symbol (GOOGL-like)
  - per-setup-rank readiness blocks B-tier (disabled) and an immature A-tier
  - account-state gate fails closed on unknown state; passes when clean
  - stale readiness blocks; dirty account blocks; unprotected position blocks
  - the strict overall gate rejects the current (bad) metrics

Run:  python verify_live_gates.py    (exit 0 = all pass)
"""
import json
import sys

import live_gates as lg
import stock_bot_1h as b

CFG = json.load(open("strategy_config.json", encoding="utf-8"))
results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# ---- trading modes -------------------------------------------------------
record("1. parse_mode valid passes through",
       lg.parse_mode("micro_live")[0] == "micro_live" and lg.parse_mode("LIVE")[0] == "live")
record("2. parse_mode unknown -> paper + warning",
       lg.parse_mode("yolo")[0] == "paper" and len(lg.parse_mode("yolo")[1]) == 1)
record("3. parse_mode non-str -> paper (fail closed)",
       lg.parse_mode(None)[0] == "paper" and lg.parse_mode(123)[0] == "paper")
record("4. real orders only in micro_live/live",
       (not lg.mode_allows_real_orders("paper"))
       and (not lg.mode_allows_real_orders("shadow_live"))
       and lg.mode_allows_real_orders("micro_live")
       and lg.mode_allows_real_orders("live"))

# ---- mode policy ---------------------------------------------------------
micro = lg.mode_policy("micro_live", CFG)
live = lg.mode_policy("live", CFG)
paper = lg.mode_policy("paper", CFG)
record("5. micro_live: real orders, max 1 position, B-tier OFF, fresh readiness req",
       micro["real_orders"] and micro["max_open_positions"] == 1
       and micro["b_tier_allowed"] is False and micro["requires_fresh_readiness"] is True)
record("6. paper: no real orders, no fresh-readiness requirement",
       paper["real_orders"] is False and paper["requires_fresh_readiness"] is False)
record("7. live: B-tier stays OFF while config b_tier_trade_enabled=False",
       live["b_tier_allowed"] is False)

# ---- symbol allowlist ----------------------------------------------------
record("8. GOOGL is watch-only (config)", lg.symbol_trade_status("GOOGL", CFG) == "watch")
record("9. AAPL is tradable by allowlist", lg.symbol_trade_status("AAPL", CFG) == "trade")
record("10. unknown symbol -> disabled (fail closed)", lg.symbol_trade_status("ZZZZ", CFG) == "disabled")

# ---- per-symbol readiness ------------------------------------------------
googl_bad = {"trades": 5, "expectancy_r": -1.2439, "profit_factor": 0.4,
             "win_rate": 0.0, "max_drawdown_pct": 12.0, "max_consecutive_losses": 5}
good_sym = {"trades": 60, "expectancy_r": 0.25, "profit_factor": 1.6,
            "win_rate": 0.55, "max_drawdown_pct": 4.0, "max_consecutive_losses": 3}
record("11. bad GOOGL metrics fail per-symbol readiness",
       not lg.all_ok(lg.evaluate_symbol_readiness(googl_bad, "GOOGL", CFG)))
record("12. healthy metrics pass per-symbol readiness",
       lg.all_ok(lg.evaluate_symbol_readiness(good_sym, "AAPL", CFG)))
record("13. missing per-symbol data fails closed",
       not lg.all_ok(lg.evaluate_symbol_readiness(None, "MSFT", CFG)))

# ---- per-rank readiness --------------------------------------------------
a_good = {"trades": 60, "expectancy_r": 0.20, "profit_factor": 1.5}
a_thin = {"trades": 3, "expectancy_r": 0.20, "profit_factor": 1.5}
b_good = {"trades": 200, "expectancy_r": 0.50, "profit_factor": 2.0}
record("14. A-tier passes only with enough sample + edge",
       lg.all_ok(lg.evaluate_setup_rank_readiness(a_good, "A", CFG))
       and not lg.all_ok(lg.evaluate_setup_rank_readiness(a_thin, "A", CFG)))
record("15. B-tier blocked even with great metrics (disabled in config)",
       not lg.all_ok(lg.evaluate_setup_rank_readiness(b_good, "B", CFG)))

# ---- account-state gate --------------------------------------------------
clean = {"readiness_fresh": True, "unprotected_positions": 0,
         "account_dirty": False, "paper_mode_passed": True}
record("16. account-state passes when clean", lg.all_ok(lg.evaluate_account_state_gate(clean, CFG)))
record("17. unknown account-state fails closed", not lg.all_ok(lg.evaluate_account_state_gate(None, CFG)))
record("18. stale readiness blocks",
       not lg.all_ok(lg.evaluate_account_state_gate({**clean, "readiness_fresh": False}, CFG)))
record("19. dirty account blocks",
       not lg.all_ok(lg.evaluate_account_state_gate({**clean, "account_dirty": True}, CFG)))
record("20. unprotected position blocks",
       not lg.all_ok(lg.evaluate_account_state_gate({**clean, "unprotected_positions": 1}, CFG)))
record("21. paper-not-passed blocks",
       not lg.all_ok(lg.evaluate_account_state_gate({**clean, "paper_mode_passed": False}, CFG)))

# ---- strict overall gate on current bad metrics --------------------------
bad_stats = {"profit_factor": 1.0, "max_consecutive_losses": 8,
             "per_symbol": {"AAPL": good_sym}, "per_rank": {"A": a_thin}}
record("22. extended gate rejects current bad metrics",
       not lg.all_ok(lg.evaluate_extended_gate(bad_stats, CFG)))
record("23. extended gate fails closed on missing stats",
       not lg.all_ok(lg.evaluate_extended_gate(None, CFG)))

# ---- bot-level fail-closed (mutating module globals, restored after) -----
_orig_paper, _orig_mode, _orig_go = b.ALPACA_PAPER, b.TRADING_MODE, b.GO_LIVE
try:
    # paper account: always allowed, no real-order block
    b.ALPACA_PAPER = True
    record("24. paper account: live_entries_allowed True", b.live_entries_allowed()[0] is True)
    record("25. paper account: _live_trading_blocked False", b._live_trading_blocked() is False)

    # real account + paper mode -> blocked (the ALPACA_PAPER=False & mode-not-live case)
    b.ALPACA_PAPER = False
    b.TRADING_MODE = "paper"
    b.GO_LIVE = False
    record("26. real acct + paper mode -> _live_trading_blocked True", b._live_trading_blocked() is True)
    blocked = True
    try:
        b.assert_order_allowed("unit-test entry")
    except RuntimeError:
        blocked = True
    else:
        blocked = False
    record("27. real acct + paper mode -> assert_order_allowed raises", blocked)

    # real account + live mode but GO_LIVE False -> still blocked
    b.TRADING_MODE = "live"
    b.GO_LIVE = False
    record("28. real acct + live mode + GO_LIVE False -> blocked", b._live_trading_blocked() is True)

    # real account + live mode + GO_LIVE True -> per-order block clears, but
    # live_entries_allowed still fails on readiness/account-state (defense in depth)
    b.GO_LIVE = True
    ok, reasons = b.live_entries_allowed()
    record("29. live+GO_LIVE: entries still blocked by readiness/account gates",
           ok is False and len(reasons) > 0, f"{len(reasons)} reasons")
finally:
    b.ALPACA_PAPER, b.TRADING_MODE, b.GO_LIVE = _orig_paper, _orig_mode, _orig_go

print("\n=== live-gates / modes verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
