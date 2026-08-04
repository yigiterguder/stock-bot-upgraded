"""Verify execution Stage 1 extraction: execution/orders.py.

Drives the four extracted order-submission functions with a FAKE TradingClient
(no Alpaca network) and proves the safety-critical behavior is unchanged:

  1) real orders are BLOCKED when ALPACA_PAPER=False and GO_LIVE=False (every
     order type: market/bracket raise, stop returns None; nothing is submitted).
  2) a bracket order requires BOTH tp_price and sl_price (ValueError otherwise).
  3) the protective stop REJECTS a wrong-sided stop (long stop >= ref price,
     short stop <= ref price) without submitting.
  4) the stop FLOORS a fractional position qty (10.7 -> 10) and REJECTS qty < 1.

Also checks the re-export identity (stock_bot_1h.X is execution.orders.X) so all
existing call sites keep resolving through the shim.

  5) (P0 Phase 1) a market order with NO declared intent is UNKNOWN and is
     REFUSED at the submission boundary; an explicitly-classified one submits.

Also checks the re-export identity (stock_bot_1h.X is execution.orders.X) so all
existing call sites keep resolving through the shim.

Run:  python verify_orders_extraction.py    (exit 0 = all pass)
"""
import os
import sys
import tempfile

# P0 Phase 1: keep this verifier's safety latch + broker lock inside a temp dir
# so it never reads or writes the real runtime state. Set before the imports
# below resolve any path.
os.environ["STOCK_BOT_STATE_DIR"] = tempfile.mkdtemp(prefix="verify_orders_")

import stock_bot_1h as b
from execution import broker_guard as bg
from execution import orders as o

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


class FakeOrder:
    def __init__(self, oid="fake-oid-1"):
        self.id = oid
        self.legs = []


class FakeTradingClient:
    """Records every submit_order call so tests can assert what (if anything)
    reached the broker. Returns a FakeOrder on success."""
    def __init__(self):
        self.submitted = []

    def submit_order(self, order_data=None):
        self.submitted.append(order_data)
        return FakeOrder()

    def get_account(self):
        # P0 Phase 1: the submission boundary resolves broker identity from the
        # account API. Fake it so no network / credential is ever needed.
        return type("_Acct", (), {"account_number": "PA-VERIFY-0001"})()


class FakePosition:
    def __init__(self, side="long", qty="10", current_price="100.0",
                 avg_entry_price="100.0"):
        self.side = side
        self.qty = qty
        self.current_price = current_price
        self.avg_entry_price = avg_entry_price


# ---- gate/client harness: save + restore the bot's live-gate globals --------
_SAVED = {k: getattr(b, k) for k in ("ALPACA_PAPER", "GO_LIVE", "TRADING_MODE")}
_SAVED["get_trading_client"] = b.get_trading_client


def _set_gate(*, paper, go_live, mode):
    b.ALPACA_PAPER = paper
    b.GO_LIVE = go_live
    b.TRADING_MODE = mode


def _install_fake_client():
    fc = FakeTradingClient()
    b.get_trading_client = lambda: fc
    return fc


def _restore():
    for k, v in _SAVED.items():
        setattr(b, k, v)


try:
    # ===== 1) real orders blocked when ALPACA_PAPER=False and GO_LIVE=False ===
    # Use a real-order mode so the ONLY thing blocking is GO_LIVE=False; this is
    # the strongest form of the gate (mode would otherwise permit real orders).
    _set_gate(paper=False, go_live=False, mode="live")
    fc = _install_fake_client()

    raised = False
    try:
        o.submit_alpaca_market_order("AAPL", "BUY", 1, "coid-m")
    except RuntimeError:
        raised = True
    record("1a. market order RAISES when blocked", raised)

    raised = False
    try:
        o.submit_alpaca_bracket_order("AAPL", "BUY", 1, 110.0, 90.0, "coid-b")
    except RuntimeError:
        raised = True
    record("1b. bracket order RAISES when blocked", raised)

    rv = o.submit_stop_loss_order("AAPL", FakePosition(side="long"), 90.0)
    record("1c. stop returns None when blocked", rv is None)

    record("1d. NOTHING was submitted to the broker while blocked", fc.submitted == [],
           f"submitted={len(fc.submitted)}")

    # also: paper endpoint disabled + paper mode is blocked for real orders
    _set_gate(paper=False, go_live=False, mode="paper")
    blocked_paper = b._live_trading_blocked()
    record("1e. _live_trading_blocked True for paper=False/go_live=False/paper-mode",
           blocked_paper is True)

    # ===== allowed path (paper endpoint) so 2-4 can exercise real submits =====
    _set_gate(paper=True, go_live=False, mode="paper")
    fc = _install_fake_client()
    # P0 Phase 1: an unclassified market order is UNKNOWN -> refused, and must
    # never reach the broker. Omitting the intent can never permit submission.
    _unknown_blocked = False
    try:
        o.submit_alpaca_market_order("AAPL", "BUY", 3, "coid-unknown")
    except bg.OrderBlocked:
        _unknown_blocked = True
    record("5a. market order with NO intent is refused (UNKNOWN fails closed)",
           _unknown_blocked)
    record("5b. the unclassified market order never reached the broker",
           fc.submitted == [], f"submitted={len(fc.submitted)}")

    parent = o.submit_alpaca_market_order("AAPL", "BUY", 3, "coid-ok",
                                          intent=bg.RISK_REDUCING_EXIT)
    ok_market = (len(fc.submitted) == 1
                 and getattr(fc.submitted[0], "symbol", None) == "AAPL"
                 and float(getattr(fc.submitted[0], "qty", 0)) == 3
                 and b._enum_norm(getattr(fc.submitted[0], "side", None)) == "buy")
    record("0. (sanity) paper market order submits with correct fields", ok_market)

    # ===== 2) bracket requires both TP and SL ================================
    fc = _install_fake_client()
    for label, tp, sl in (("missing SL", 110.0, None),
                          ("missing TP", None, 90.0),
                          ("missing both", None, None)):
        raised = False
        try:
            o.submit_alpaca_bracket_order("AAPL", "BUY", 1, tp, sl, "coid")
        except ValueError:
            raised = True
        record(f"2. bracket rejects {label} (ValueError)", raised)
    record("2d. no partial bracket reached the broker", fc.submitted == [])
    # with both present it submits a BRACKET order class
    parent = o.submit_alpaca_bracket_order("AAPL", "BUY", 2, 110.0, 90.0, "coid-ok")
    sub = fc.submitted[-1] if fc.submitted else None
    record("2e. bracket with both TP+SL submits", sub is not None and isinstance(parent, FakeOrder))
    record("2f. submitted order carries TP and SL children",
           getattr(sub, "take_profit", None) is not None
           and getattr(sub, "stop_loss", None) is not None)

    # ===== 3) stop rejects wrong-sided stop =================================
    fc = _install_fake_client()
    # long: stop must be BELOW ref; 105 >= 100 -> reject
    rv = o.submit_stop_loss_order("AAPL", FakePosition(side="long", current_price="100"), 105.0)
    record("3a. long stop at/above ref rejected (False)", rv is False)
    # short: stop must be ABOVE ref; 95 <= 100 -> reject
    rv = o.submit_stop_loss_order("AAPL", FakePosition(side="short", current_price="100"), 95.0)
    record("3b. short stop at/below ref rejected (False)", rv is False)
    record("3c. no wrong-sided stop reached the broker", fc.submitted == [])
    # correctly-sided long stop (95 < 100) submits
    rv = o.submit_stop_loss_order("AAPL", FakePosition(side="long", current_price="100", qty="5"), 95.0)
    record("3d. correctly-sided stop submits (truthy id)", bool(rv) and len(fc.submitted) == 1)

    # ===== 4) stop floors fractional qty and rejects qty<1 ==================
    fc = _install_fake_client()
    rv = o.submit_stop_loss_order("AAPL", FakePosition(side="long", qty="10.7", current_price="100"), 95.0)
    floored = fc.submitted[-1] if fc.submitted else None
    record("4a. fractional position qty floored 10.7 -> 10",
           floored is not None and int(getattr(floored, "qty", 0)) == 10)
    # qty < 1 -> reject, nothing submitted
    before = len(fc.submitted)
    rv = o.submit_stop_loss_order("AAPL", FakePosition(side="long", qty="0.4", current_price="100"), 95.0)
    record("4b. qty<1 rejected (False), no submit",
           rv is False and len(fc.submitted) == before)
    # non-numeric qty -> reject (defensive)
    rv = o.submit_stop_loss_order("AAPL", FakePosition(side="long", qty="abc", current_price="100"), 95.0)
    record("4c. non-numeric qty rejected (False)", rv is False)
finally:
    _restore()

# ===== re-export identity (call sites resolve through the shim) =============
for n in ("normalize_order_price", "submit_alpaca_market_order",
          "submit_alpaca_bracket_order", "submit_stop_loss_order"):
    record(f"5. bot.{n} IS execution.orders.{n}", getattr(b, n) is getattr(o, n))
src = open("stock_bot_1h.py", encoding="utf-8").read()
record("5e. no stale order-fn defs remain in bot",
       all(f"def {n}(" not in src for n in
           ("submit_alpaca_market_order", "submit_alpaca_bracket_order",
            "submit_stop_loss_order", "normalize_order_price")))
record("5f. tick rounding preserved (>=1 -> 2dp, <1 -> 4dp)",
       o.normalize_order_price(123.456) == 123.46 and o.normalize_order_price(0.123456) == 0.1235)

print("\n=== order-submission extraction (execution Stage 1) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
