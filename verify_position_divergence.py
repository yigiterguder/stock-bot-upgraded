"""Broker/local position divergence regression coverage (audit-only) — fakes only.

Drives the divergence-detection surface that gates new entries with SYNTHETIC
fixtures (no SDK, no network, no credentials) and asserts that any disagreement
between the BROKER's live positions/orders and the bot's intended local universe
is detected and quarantined: the account is flagged dirty, the diverging symbol
is routed to the managed (safety) set, and it is NEVER silently promoted into the
entry universe. It places no orders and reads no real broker state; it creates no
repo-local files.

Design principle (matches the codebase): the BROKER is the source of truth for
positions/orders. Local config declares only what the bot INTENDS to trade. When
the two diverge — an untracked broker position, a disabled symbol still holding a
position, a working order the bot didn't expect — the safe response is fail-closed:
block new entries (dirty) and manage the stray position for protection only. These
checks pin that contract so a regression can't let a diverging symbol become
entry-eligible or clear the dirty flag.

Detection surface under test (all pure / fixture-drivable):
  * risk.exposure.is_account_dirty(prescan)
  * live_gates.managed_universe(cfg, broker_positions, broker_orders, pending_orders)
  * stock_bot_1h.build_runtime_account_state(...) ->
    live_gates.evaluate_account_state_gate(state, cfg)

Covers:
  1. Clean account (no broker pos/orders) -> not dirty, empty lists.
  2. Untracked broker POSITION -> dirty, listed in open_positions.
  3. Untracked broker working ORDER -> dirty, listed in working_orders.
  4. Multiple simultaneous divergences aggregate across symbols.
  5. Explicit empty orders / pos=None -> not dirty (no false positive).
  6. managed_universe: untracked broker symbol is MANAGED, never entry-eligible.
  7. managed_universe: disabled symbol holding a position is MANAGED, never entry.
  8. managed_universe: broker order / local pending on a stray symbol -> managed.
  9. managed_universe: the entry set equals the trade bucket regardless of any
     broker/pending state injected (divergence can never widen entries).
 10. End-to-end: an untracked broker position is BOTH dirty AND managed-not-entry.
 11. build_runtime_account_state plumbs account_dirty/unprotected/lists faithfully
     (bool/int coercion) into the account-state gate payload.
 12. evaluate_account_state_gate FAILS CLOSED on dirty=True, unprotected>0, and on
     unknown (None) dirty/unprotected values.
 13. The audit pulls in no alpaca-py / broker SDK and writes no repo-local files.

Run:  python verify_position_divergence.py     (exit 0 = all pass)
"""
from __future__ import annotations

import os
import sys
import types

import risk.exposure as exposure
import live_gates as lg
import stock_bot_1h as b


results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def _emit_and_exit():
    print("\n=== broker/local position divergence regression coverage ===")
    all_ok = True
    for name, ok, detail in results:
        all_ok = all_ok and ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
    print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
    sys.exit(0 if all_ok else 1)


def _all_ok(gate_results):
    return lg.all_ok(gate_results)


# A broker position/order object only needs to be non-None for divergence
# detection; the predicates inspect presence, not contents.
def _pos():
    return types.SimpleNamespace(symbol="X", qty="1", current_price="100")


def _order():
    return types.SimpleNamespace(id="o1", symbol="X")


_repo = os.path.dirname(os.path.abspath(__file__))
_repo_listing_before = set(os.listdir(_repo))

# Intended local universe: only AAPL is tradable; MSFT watch-only; TSLA disabled.
CFG = {"symbols": {"trade_symbols": ["AAPL"],
                   "watch_symbols": ["MSFT"],
                   "disabled_symbols": ["TSLA"]}}

# ===== 1. clean account -> not dirty =======================================
clean = exposure.is_account_dirty({
    "AAPL": {"pos": None, "orders": []},
    "MSFT": {"pos": None, "orders": []},
})
record("1a. clean account is not dirty", clean["dirty"] is False)
record("1b. clean account lists no open positions", clean["open_positions"] == [])
record("1c. clean account lists no working orders", clean["working_orders"] == [])

# ===== 2. untracked broker POSITION -> dirty ===============================
d_pos = exposure.is_account_dirty({"ZZZ": {"pos": _pos(), "orders": []}})
record("2a. untracked broker position flags account dirty", d_pos["dirty"] is True)
record("2b. untracked broker position is listed in open_positions",
       d_pos["open_positions"] == ["ZZZ"])
record("2c. untracked broker position adds no phantom working order",
       d_pos["working_orders"] == [])

# ===== 3. untracked working ORDER (no position) -> dirty ===================
d_ord = exposure.is_account_dirty({"QQQ": {"pos": None, "orders": [_order()]}})
record("3a. untracked working order flags account dirty", d_ord["dirty"] is True)
record("3b. untracked working order is listed in working_orders",
       d_ord["working_orders"] == ["QQQ"])
record("3c. working-order-only divergence lists no open position",
       d_ord["open_positions"] == [])

# ===== 4. multiple simultaneous divergences aggregate ======================
d_multi = exposure.is_account_dirty({
    "AAA": {"pos": _pos(), "orders": []},
    "BBB": {"pos": None, "orders": [_order()]},
    "CCC": {"pos": _pos(), "orders": [_order()]},
})
record("4a. multi-divergence flags dirty", d_multi["dirty"] is True)
record("4b. every position symbol captured",
       sorted(d_multi["open_positions"]) == ["AAA", "CCC"])
record("4c. every working-order symbol captured",
       sorted(d_multi["working_orders"]) == ["BBB", "CCC"])

# ===== 5. explicit empty state -> no false positive ========================
d_empty = exposure.is_account_dirty({"AAPL": {"pos": None, "orders": []}})
record("5. pos=None + empty orders is not a divergence", d_empty["dirty"] is False)

# ===== 6. untracked broker symbol is MANAGED, never entry-eligible =========
u = lg.managed_universe(CFG, broker_positions=["ZZZ"])
record("6a. untracked broker position enters the managed set",
       "ZZZ" in u["managed_symbols"])
record("6b. untracked broker position is NOT entry-eligible",
       "ZZZ" not in u["entry_symbols"])
record("6c. untracked broker position is NOT a watch candidate",
       "ZZZ" not in u["watch_symbols"])

# ===== 7. disabled symbol holding a position is managed, never entry =======
u_dis = lg.managed_universe(CFG, broker_positions=["TSLA"])
record("7a. disabled symbol with a broker position is managed (protection)",
       "TSLA" in u_dis["managed_symbols"])
record("7b. disabled symbol with a broker position is never entry-eligible",
       "TSLA" not in u_dis["entry_symbols"])
record("7c. disabled symbol with no broker state is not managed",
       "TSLA" not in lg.managed_universe(CFG)["managed_symbols"])

# ===== 8. stray broker order / local pending -> managed ====================
u_ord = lg.managed_universe(CFG, broker_orders=["QQQ"])
record("8a. stray broker order makes its symbol managed, not entry",
       "QQQ" in u_ord["managed_symbols"] and "QQQ" not in u_ord["entry_symbols"])
u_pend = lg.managed_universe(CFG, pending_orders=["PEND"])
record("8b. local pending order makes its symbol managed, not entry",
       "PEND" in u_pend["managed_symbols"] and "PEND" not in u_pend["entry_symbols"])

# ===== 9. entry set is invariant under any injected broker/pending state ====
entry_baseline = lg.managed_universe(CFG)["entry_symbols"]
entry_under_divergence = lg.managed_universe(
    CFG, broker_positions=["ZZZ", "TSLA"], broker_orders=["QQQ"],
    pending_orders=["PEND"])["entry_symbols"]
record("9a. entry universe equals the trade bucket only", entry_baseline == ["AAPL"])
record("9b. divergence never widens the entry universe",
       entry_under_divergence == entry_baseline == ["AAPL"])

# ===== 10. end-to-end: divergence is BOTH dirty AND managed-not-entry =======
prescan = {"ZZZ": {"pos": _pos(), "orders": []}}
dirty = exposure.is_account_dirty(prescan)
uni = lg.managed_universe(CFG, broker_positions=list(prescan.keys()))
record("10. untracked broker position is dirty AND quarantined to managed-only",
       dirty["dirty"] is True
       and "ZZZ" in uni["managed_symbols"]
       and "ZZZ" not in uni["entry_symbols"])

# ===== 11. build_runtime_account_state plumbs values faithfully ============
state = b.build_runtime_account_state(
    unprotected_positions=3,
    account_dirty=1,                       # truthy non-bool -> coerced to True
    open_positions=["AAPL"],
    open_orders=["MSFT"],
    pending_local_orders=["TSLA"],
)
record("11a. account_dirty coerced to bool True", state["account_dirty"] is True)
record("11b. unprotected_positions coerced to int", state["unprotected_positions"] == 3
       and isinstance(state["unprotected_positions"], int))
record("11c. divergence symbol lists carried through",
       state["open_positions"] == ["AAPL"] and state["open_orders"] == ["MSFT"]
       and state["pending_local_orders"] == ["TSLA"])
record("11d. payload exposes paper_mode_passed key for the gate",
       "paper_mode_passed" in state)

# ===== 12. account-state gate FAILS CLOSED on divergence / unknown =========
GATE_CFG = {"live_gates": {"require_no_dirty_account_state": True,
                           "require_no_unprotected_positions": True,
                           "require_fresh_readiness_report": False,
                           "require_paper_mode_passed_before_live": False}}
clean_state = {"account_dirty": False, "unprotected_positions": 0}
record("12a. clean account passes the not-dirty gate",
       _all_ok(lg.evaluate_account_state_gate(clean_state, GATE_CFG)) is True)
record("12b. dirty account fails the not-dirty gate",
       _all_ok(lg.evaluate_account_state_gate(
           {**clean_state, "account_dirty": True}, GATE_CFG)) is False)
record("12c. unprotected position count > 0 fails the gate",
       _all_ok(lg.evaluate_account_state_gate(
           {**clean_state, "unprotected_positions": 2}, GATE_CFG)) is False)
record("12d. unknown (None) account_dirty fails CLOSED",
       _all_ok(lg.evaluate_account_state_gate(
           {"account_dirty": None, "unprotected_positions": 0}, GATE_CFG)) is False)
record("12e. unknown (None) unprotected count fails CLOSED",
       _all_ok(lg.evaluate_account_state_gate(
           {"account_dirty": False, "unprotected_positions": None}, GATE_CFG)) is False)
record("12f. wholly-unknown state (None) fails CLOSED",
       _all_ok(lg.evaluate_account_state_gate(None, GATE_CFG)) is False)

# ===== 13. no SDK pulled in, no repo files written =========================
record("13a. divergence audit uses no alpaca-py / broker SDK",
       "alpaca" not in sys.modules,
       "alpaca present in sys.modules" if "alpaca" in sys.modules else "")
record("13b. no real TradingClient constructed during the audit",
       b._trading_client is None)
_new = [f for f in (set(os.listdir(_repo)) - _repo_listing_before)
        if "__pycache__" not in f and not f.endswith(".pyc")]
record("13c. audit created no repo-local files", not _new,
       f"new={_new}" if _new else "")

_emit_and_exit()
