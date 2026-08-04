"""Verify execution Stage 2 extraction: execution/protection.py.

Drives the extracted protection-verification + recovery logic with fake broker
order/position objects (no Alpaca) and proves the safety classification is
unchanged:

  1) a long position with no stop is detected as UNPROTECTED.
  2) a short position with no stop is detected as UNPROTECTED.
  3) a wrong-sided protective stop is rejected (never submitted).
  4) an underprotected position (stop qty < position qty) is detected.
  5) a clean bracket (stop+limit legs) and a clean stop-only state both pass.
  6) dirty / unknown broker account state blocks new entries (fail closed).

Also checks the re-export identity so the bot's call sites keep resolving.

Run:  python verify_protection_extraction.py    (exit 0 = all pass)
"""
import os
import sys
import tempfile

# P0 Phase 1: keep this verifier's safety latch + broker lock files inside a
# temp dir so it never creates anything under the real runtime state dir.
os.environ["STOCK_BOT_STATE_DIR"] = tempfile.mkdtemp(prefix="verify_protection_")

import stock_bot_1h as b
from execution import protection as prot
import live_gates as lg
import signal_status  # noqa: F401  (import-safety sanity)

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


class FakeOrder:
    def __init__(self, *, order_type="market", status="new", side="sell",
                 qty=0, stop_price=None, limit_price=None, oid="o1",
                 client_order_id="", legs=None):
        self.order_type = order_type
        self.status = status
        self.side = side
        self.qty = qty
        self.stop_price = stop_price
        self.limit_price = limit_price
        self.id = oid
        self.client_order_id = client_order_id
        self.legs = legs or []


class FakePosition:
    def __init__(self, *, side="long", qty="10", current_price="100.0",
                 avg_entry_price="100.0"):
        self.side = side
        self.qty = qty
        self.current_price = current_price
        self.avg_entry_price = avg_entry_price


def stop(qty, *, status="new", sp=95.0):
    return FakeOrder(order_type="stop", status=status, qty=qty, stop_price=sp)


def limit(qty, *, status="new", lp=110.0):
    return FakeOrder(order_type="limit", status=status, qty=qty, limit_price=lp)


# ===== 1) long position with no stop -> UNPROTECTED =========================
record("1a. long, no orders -> UNPROTECTED",
       prot._classify_protection([], position_qty=10) == "UNPROTECTED")
record("1b. long, only a (non-protective) limit -> UNPROTECTED",
       prot._classify_protection([limit(10)], position_qty=10) == "UNPROTECTED")
record("1c. _sum_stop_closing_qty is 0 when no stop present",
       prot._sum_stop_closing_qty([limit(10)]) == 0.0)

# ===== 2) short position with no stop -> UNPROTECTED ========================
# classification is qty/orders driven; prove a short with no live stop is unprotected.
record("2a. short, no orders -> UNPROTECTED",
       prot._classify_protection([], position_qty=7) == "UNPROTECTED")
record("2b. short, only a canceled (dead) stop -> UNPROTECTED",
       prot._classify_protection([stop(7, status="canceled")], position_qty=7) == "UNPROTECTED")

# ===== 3) wrong-sided protective stop is rejected ===========================
# submit_stop_loss_order (re-exported; lives in execution.orders) rejects a stop
# on the wrong side of the reference price BEFORE submitting.
_saved = {k: getattr(b, k) for k in ("ALPACA_PAPER", "GO_LIVE", "TRADING_MODE")}
_saved["get_trading_client"] = b.get_trading_client


class _FakeClient:
    def __init__(self):
        self.submitted = []

    def submit_order(self, order_data=None):
        self.submitted.append(order_data)
        class _O:  # noqa
            id = "fake"
        return _O()


try:
    b.ALPACA_PAPER = True          # paper endpoint -> gate allows, so only the
    b.GO_LIVE = False              # side-check can block
    b.TRADING_MODE = "paper"
    fc = _FakeClient()
    b.get_trading_client = lambda: fc
    # long position, current=100, stop at 105 (>= ref) -> must be rejected
    rv_long = b.submit_stop_loss_order("AAPL", FakePosition(side="long", current_price="100"), 105.0)
    record("3a. long stop at/above ref rejected (False)", rv_long is False)
    # short position, current=100, stop at 95 (<= ref) -> must be rejected
    rv_short = b.submit_stop_loss_order("AAPL", FakePosition(side="short", current_price="100"), 95.0)
    record("3b. short stop at/below ref rejected (False)", rv_short is False)
    record("3c. no wrong-sided stop reached the broker", fc.submitted == [])
    # a correctly-sided stop DOES submit (control)
    rv_ok = b.submit_stop_loss_order("AAPL", FakePosition(side="long", current_price="100", qty="5"), 95.0)
    record("3d. correctly-sided stop submits (control)", bool(rv_ok) and len(fc.submitted) == 1)
finally:
    for k, v in _saved.items():
        setattr(b, k, v)

# ===== 4) underprotected position detected ==================================
record("4a. stop qty(5) < position qty(10) -> UNDERPROTECTED",
       prot._classify_protection([stop(5)], position_qty=10) == "UNDERPROTECTED")
record("4b. _sum_stop_closing_qty reports the partial coverage (5.0)",
       prot._sum_stop_closing_qty([stop(5)]) == 5.0)
record("4c. _existing_stop_price_from_orders recovers the partial stop level",
       prot._existing_stop_price_from_orders([stop(5, sp=95.0)]) == 95.0)

# ===== 5) clean bracket / stop-only states pass =============================
# bracket parent (entry filled) with live stop + limit legs covering full qty
bracket = FakeOrder(order_type="market", status="filled", legs=[
    stop(10), limit(10),
])
record("5a. clean bracket (stop+limit legs, full qty) -> FULLY_PROTECTED",
       prot._classify_protection([bracket], position_qty=10) == "FULLY_PROTECTED")
record("5b. clean stop-only (full qty, no limit) -> STOP_ONLY_PROTECTED",
       prot._classify_protection([stop(10)], position_qty=10) == "STOP_ONLY_PROTECTED")
active = prot.get_active_protective_stop([bracket], position_qty=10)
record("5c. get_active_protective_stop finds the live bracket stop leg",
       active is not None and active["qty"] == 10.0 and active["is_leg"] is True)
# a clean state is NOT a recovery candidate
record("5d. FULLY/STOP_ONLY are not unprotected/underprotected",
       prot._classify_protection([stop(10)], position_qty=10) not in ("UNPROTECTED", "UNDERPROTECTED"))

# ===== 6) dirty / unknown broker state blocks new entries (fail closed) =====
CFG = {"live_gates": {"require_no_dirty_account_state": True,
                      "require_no_unprotected_positions": True,
                      "require_fresh_readiness_report": True,
                      "require_paper_mode_passed_before_live": False}}
clean_state = {"account_dirty": False, "unprotected_positions": 0, "readiness_fresh": True}
dirty_state = dict(clean_state, account_dirty=True)
unknown_state = {}  # all unknown -> None
record("6a. clean account state passes the account gate",
       lg.all_ok(lg.evaluate_account_state_gate(clean_state, CFG)) is True)
record("6b. dirty account state BLOCKS (gate fails)",
       lg.all_ok(lg.evaluate_account_state_gate(dirty_state, CFG)) is False)
record("6c. unknown/None account state fails CLOSED (blocks)",
       lg.all_ok(lg.evaluate_account_state_gate(unknown_state, CFG)) is False)
record("6d. unprotected position present BLOCKS new entries",
       lg.all_ok(lg.evaluate_account_state_gate(dict(clean_state, unprotected_positions=1), CFG)) is False)

# ===== re-export identity: bot call sites resolve through the shim ==========
for n in ("get_active_protective_stop", "summarize_position_protection",
          "_sum_stop_closing_qty", "_sum_pending_close_market_qty",
          "_classify_protection", "_existing_stop_price_from_orders",
          "_verify_recovery_and_journal", "recover_unprotected_position",
          "check_and_protect", "_DEAD_ORDER_STATUSES"):
    record(f"7. bot.{n} IS execution.protection.{n}", getattr(b, n) is getattr(prot, n))
src = open("stock_bot_1h.py", encoding="utf-8").read()
record("7e. no stale protection defs remain in bot",
       all(f"def {n}(" not in src for n in
           ("get_active_protective_stop", "_classify_protection",
            "recover_unprotected_position", "check_and_protect")))

print("\n=== protection/reconciliation extraction (execution Stage 2) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
