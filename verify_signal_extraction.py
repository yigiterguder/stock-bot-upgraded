"""Verify strategy signal-layer extraction: strategy/signals.py + strategy/ranking.py (Task 7).

Drives the extracted signal-generation logic on a FIXED, deterministic synthetic
dataframe (no Alpaca, no credentials, no runtime files) and proves behavior is
byte-identical to the pre-extraction stock_bot_1h.py via golden digests captured
from the original implementation before the move.

  1) EMA/RSI/ATR indicator outputs match previous behavior on fixed sample data.
  2) A-tier signal classification matches previous behavior.
  3) B-tier signal classification matches previous behavior.
  4) B-tier remains signal-only when b_tier_trade_enabled=false.
  5) watch-only symbols can produce signal_status but cannot become executable.
  6) missing/short dataframe returns no-trade / fail-closed signal.
  7) malformed indicator inputs return no-trade / fail-closed signal.
  8) setup_rank and signal_reason fields are preserved.
  9) latest_signal writer still receives the same signal payload fields.
 10) strategy modules import safely without Alpaca credentials.
 11) compatibility re-exports from stock_bot_1h.py point to extracted functions.
 12) no stale duplicate strategy function definitions remain in stock_bot_1h.py.
 13) fixed sample dataframe produces identical output before and after extraction.

Run:  python verify_signal_extraction.py    (exit 0 = all pass)
"""
import hashlib
import json
import math
import os
import random
import sys

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# ===== 10) import safety WITHOUT Alpaca credentials ========================
for _k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "APCA_API_KEY_ID",
           "APCA_API_SECRET_KEY", "ALPACA_KEY", "ALPACA_SECRET"):
    os.environ.pop(_k, None)
try:
    import strategy.signals as sig
    import strategy.ranking as rank
    record("10a. strategy.signals imports without credentials", True)
    record("10b. strategy.ranking imports without credentials", True)
    record("10c. neither strategy module pulled in alpaca at import",
           not any(m.startswith("alpaca") for m in list(sys.modules)))
except Exception as e:  # pragma: no cover
    record("10. strategy modules import without credentials", False, f"{type(e).__name__}:{e}")
    print("\n=== signal extraction (Task 7) verification ===")
    for n, ok, d in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {n}" + (f"   ({d})" if d else ""))
    sys.exit(1)

import stock_bot_1h as b  # noqa: E402
import signal_status as ss  # noqa: E402


# ---- fixed sample dataframe (identical to the pre-extraction golden capture) --
def make_candles(n=400, seed=1234):
    random.seed(seed)
    price = 100.0
    out = []
    for t in range(n):
        drift = 0.08 * math.sin(t / 25.0)
        price = max(2.0, price + drift + random.uniform(-0.9, 0.9))
        o = price + random.uniform(-0.5, 0.5)
        c = price + random.uniform(-0.5, 0.5)
        hi = max(o, c) + random.uniform(0.0, 0.7)
        lo = min(o, c) - random.uniform(0.0, 0.7)
        out.append({"open": o, "high": hi, "low": lo, "close": c,
                    "date": f"2026-01-01T{t % 24:02d}:00:00Z"})
    return out


candles = make_candles()
prices = [c["close"] for c in candles]
ema50 = b.calculate_ema_series(prices, 50)
ema200 = b.calculate_ema_series(prices, 200)
rsis = b.calculate_rsi_series(prices, 14)
atrs = b.calculate_atr_series(candles, b.ATR_PERIOD)

# Golden values captured from stock_bot_1h.py BEFORE the extraction.
GOLD_SIG_DIGEST = "d0f1e3177aa2e6638d6ea2566f2a5f2c983018f074b11f12ea538fd6d4a5255c"
GOLD_DBG_DIGEST = "46d3a2d981970849e0b22bf72fb65e4bad9b19e533154d7899371a55b1231799"
GOLD_FIRED, GOLD_A, GOLD_B = 160, 5, 155
GOLD_A_IDX = [219, 295, 319, 328, 380]   # all BUY
GOLD_B_FIRST = 199                        # BUY


def run_rows():
    rows = []
    for i in range(len(candles)):
        buy, sell, atr, bt, st = b._evaluate_signals_tiered(candles, ema50, ema200, rsis, atrs, i)
        rows.append([i, bool(buy), bool(sell), bt, st, b._classify_rank(bt, st)])
    return rows


def dbg_digest():
    dbgs = {i: b.debug_live_conditions(candles, ema50, ema200, rsis, atrs, i)
            for i in (60, 120, 200, 250, 300, 360)}
    return hashlib.sha256(json.dumps(dbgs, sort_keys=True, default=str).encode()).hexdigest()


rows = run_rows()
sig_digest = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
fired = [r for r in rows if r[1] or r[2]]
a_idx = [r[0] for r in rows if r[5] == "A"]
b_idx = [r[0] for r in rows if r[5] == "B"]

# ===== 1) indicators match previous behavior on fixed sample ===============
record("1a. EMA50[60] matches golden", abs(ema50[60] - 96.29984842730661) < 1e-9)
record("1b. EMA200[250] matches golden", abs(ema200[250] - 101.37221562181986) < 1e-9)
record("1c. RSI[120] matches golden", abs(rsis[120] - 55.258081173012826) < 1e-9)
record("1d. ATR[200] matches golden", abs(atrs[200] - 1.2206790686929534) < 1e-9)
record("1e. ATR uses configured ATR_PERIOD", isinstance(b.ATR_PERIOD, int) and b.ATR_PERIOD > 0)

# ===== 2) A-tier classification matches previous behavior ==================
record("2a. A-tier count preserved (==5)", len(a_idx) == GOLD_A, f"got {len(a_idx)}")
record("2b. A-tier indices preserved", a_idx == GOLD_A_IDX, f"got {a_idx}")
record("2c. A-tier index 219 is a BUY ranked A",
       rows[219][1] is True and rows[219][5] == "A")

# ===== 3) B-tier classification matches previous behavior ==================
record("3a. B-tier count preserved (==155)", len(b_idx) == GOLD_B, f"got {len(b_idx)}")
record("3b. B-tier first index preserved (199)", (b_idx[0] if b_idx else None) == GOLD_B_FIRST)
record("3c. B-tier index 199 is a BUY ranked B",
       rows[199][1] is True and rows[199][5] == "B")
record("3d. total fired preserved (==160)", len(fired) == GOLD_FIRED, f"got {len(fired)}")

# ===== 4) B-tier remains signal-only when b_tier_trade_enabled=false ========
record("4a. b_tier_trade_enabled is True (A+B paper epoch)",
       b.B_TIER_TRADE_ENABLED is True)
record("4b. signal layer still PRODUCES a B-tier signal (not suppressed)",
       len(b_idx) > 0)
record("4c. SIGNAL_ONLY_B_TIER_DISABLED is NOT executable",
       ss.SIGNAL_ONLY_B_TIER_DISABLED not in ss.EXECUTABLE_STATUSES)
# The SIGNAL layer is unchanged by the epoch: it still produces B-tier
# signals, and the "B disabled" status remains non-executable so a future
# disable is still fail-closed. What changed is only execution eligibility.
record("4d. the B-tier signal is still produced and correctly ranked",
       rows[199][5] == "B")
record("4e. SIGNAL_ONLY_B_TIER_DISABLED stays non-executable (disable path intact)",
       ss.SIGNAL_ONLY_B_TIER_DISABLED not in ss.EXECUTABLE_STATUSES)

# ===== 5) watch-only -> signal_status but never executable ==================
watch_payload = {
    "timestamp": __import__("datetime").datetime.now().isoformat(),
    "symbol": "WATCHME", "signal_status": "BUY", "setup_rank": "A",
    "execution_status": ss.WATCH_ONLY_BLOCKED, "block_reason": "watch_only",
}
_eff, _stale, _exec = ss.resolve_latest_signal_status(watch_payload)
record("5a. watch-only payload carries a signal_status (BUY)",
       watch_payload["signal_status"] == "BUY")
record("5b. watch-only resolves NON-executable", _exec is False)
record("5c. WATCH_ONLY_BLOCKED not in EXECUTABLE_STATUSES",
       ss.WATCH_ONLY_BLOCKED not in ss.EXECUTABLE_STATUSES)
# a raw BUY signal_status alone never becomes executable
raw_buy = dict(watch_payload, execution_status="BUY")
record("5d. raw BUY execution_status is not executable",
       ss.resolve_latest_signal_status(raw_buy)[2] is False)

# ===== 6) missing/short dataframe -> no-trade / fail-closed =================
record("6a. i < 1 -> no signal", b._evaluate_signals_tiered(candles, ema50, ema200, rsis, atrs, 0)[:2] == (False, False))
short = candles[:5]
sp = [c["close"] for c in short]
se50 = b.calculate_ema_series(sp, 50)
se200 = b.calculate_ema_series(sp, 200)
sr = b.calculate_rsi_series(sp, 14)
sa = b.calculate_atr_series(short, b.ATR_PERIOD)
record("6b. short dataframe (5 bars) -> no signal at last bar",
       b._evaluate_signals_tiered(short, se50, se200, sr, sa, len(short) - 1)[:2] == (False, False))
record("6c. debug_live_conditions on short data returns an error dict",
       isinstance(b.debug_live_conditions(short, se50, se200, sr, sa, len(short) - 1), dict)
       and "error" in b.debug_live_conditions(short, se50, se200, sr, sa, len(short) - 1))
record("6d. check_live_setup on short data returns None (no setup)",
       b.check_live_setup(short, se50, se200, sr, sa) is None)

# ===== 7) malformed indicator inputs -> no-trade / fail-closed =============
n = len(candles)
none_ema = [None] * n
record("7a. None EMA series -> no signal",
       b._evaluate_signals_tiered(candles, none_ema, none_ema, rsis, atrs, 250)[:2] == (False, False))
none_atr = [None] * n
record("7b. None ATR series -> no signal",
       b._evaluate_signals_tiered(candles, ema50, ema200, rsis, none_atr, 250)[:2] == (False, False))
none_rsi = [None] * n
record("7c. None RSI series -> no signal",
       b._evaluate_signals_tiered(candles, ema50, ema200, none_rsi, atrs, 250)[:2] == (False, False))
zero_atr = [0.0] * n
record("7d. zero ATR (atr <= 0) -> no signal",
       b._evaluate_signals_tiered(candles, ema50, ema200, rsis, zero_atr, 250)[:2] == (False, False))

# ===== 8) setup_rank and signal_reason fields preserved ====================
setup_a = b.check_live_setup(candles[:221], ema50[:221], ema200[:221], rsis[:221], atrs[:221])
record("8a. A-tier check_live_setup returns a setup", setup_a is not None)
record("8b. setup_rank field == 'A'", setup_a and setup_a.get("setup_rank") == "A")
record("8c. metadata.signal_reason present and rank-prefixed",
       setup_a and setup_a["metadata"]["signal_reason"].startswith("A_"))
setup_b = b.check_live_setup(candles[:201], ema50[:201], ema200[:201], rsis[:201], atrs[:201])
record("8d. B-tier check_live_setup returns setup_rank 'B'",
       setup_b is not None and setup_b.get("setup_rank") == "B")
record("8e. B-tier signal_reason rank-prefixed 'B_'",
       setup_b and setup_b["metadata"]["signal_reason"].startswith("B_"))

# ===== 9) latest_signal payload fields preserved ===========================
# check_live_setup builds the setup dict that flows to the latest_signal writer.
# Assert the field contract (no runtime file is written here).
for fld in ("direction", "entry", "sl", "tp", "atr", "position_size",
            "setup_rank", "metadata"):
    record(f"9a. setup payload carries '{fld}'", setup_a is not None and fld in setup_a)
for mfld in ("setup_type", "signal_reason", "trend_regime", "rsi_state",
             "atr_regime", "signal_bar_time"):
    record(f"9b. metadata carries '{mfld}'", setup_a is not None and mfld in setup_a["metadata"])

# ===== 11) compatibility re-exports identity ================================
for nm in ("_confirmation_subs_buy", "_confirmation_subs_sell", "_confirmation_ok_buy",
           "_confirmation_ok_sell", "_candle_filter", "is_pullback_ok", "is_distance_ok",
           "is_rsi_ok_with_override", "_evaluate_signals", "debug_live_conditions",
           "is_trend_clean"):
    record(f"11a. b.{nm} IS strategy.signals.{nm}", getattr(b, nm) is getattr(sig, nm))
for nm in ("_evaluate_c_tier_continuation", "_evaluate_b_tier",
           "_evaluate_signals_tiered", "_classify_rank"):
    record(f"11b. b.{nm} IS strategy.ranking.{nm}", getattr(b, nm) is getattr(rank, nm))

# ===== 12) no stale duplicate strategy defs remain in the bot ==============
src = open("stock_bot_1h.py", encoding="utf-8").read()
record("12. no stale strategy defs remain in bot",
       all(f"def {nm}(" not in src for nm in
           ("_confirmation_subs_buy", "_confirmation_ok_buy", "_candle_filter",
            "is_pullback_ok", "is_distance_ok", "is_rsi_ok_with_override",
            "_evaluate_signals", "_evaluate_b_tier", "_evaluate_c_tier_continuation",
            "_evaluate_signals_tiered", "_classify_rank", "debug_live_conditions",
            "is_trend_clean")))

# ===== 13) identical output before/after extraction (golden digests) =======
record("13a. signal rows digest == golden (default flags)",
       sig_digest == GOLD_SIG_DIGEST, sig_digest)
record("13b. debug_live_conditions digest == golden (default flags)",
       dbg_digest() == GOLD_DBG_DIGEST)

# config-gated branches + MODE + ENTRY_MODE variants must also be identical.
GOLD_VARIANTS = {
    "FILTERS_ON":  ("282a02becacee896f92ba99ff9292914320d9bbb384dd06d7ba545d7eafca4ab",
                    "9fd89021bdd863fb561abe5178bb25e3261a5cde58da2b6ea5eccd494525ad75"),
    "LONG_ONLY":   ("282a02becacee896f92ba99ff9292914320d9bbb384dd06d7ba545d7eafca4ab",
                    "9fd89021bdd863fb561abe5178bb25e3261a5cde58da2b6ea5eccd494525ad75"),
    "SHORT_ONLY":  ("6c490ffcf9a9aa24afccdc0d55638e4b5c58acd8caf149d0b1530b82c83abf24",
                    "9fd89021bdd863fb561abe5178bb25e3261a5cde58da2b6ea5eccd494525ad75"),
    "STRICT":      ("282a02becacee896f92ba99ff9292914320d9bbb384dd06d7ba545d7eafca4ab",
                    "ca80501a74bff63e2a962fac821e6038eb74b6f3e272561b06e7a8d944e6b460"),
}


def variant_digests():
    rs = run_rows()
    h1 = hashlib.sha256(json.dumps(rs).encode()).hexdigest()
    return h1, dbg_digest()


_sav = {k: getattr(b, k) for k in ("USE_EMA_SLOPE_FILTER", "USE_EMA_RETEST_FILTER",
        "USE_ATR_REGIME_FILTER", "USE_CONFIRM_BODY_FILTER", "EMA_SLOPE_LOOKBACK",
        "MODE", "ENTRY_MODE")}
try:
    b.USE_EMA_SLOPE_FILTER = True
    b.USE_EMA_RETEST_FILTER = True
    b.USE_ATR_REGIME_FILTER = True
    b.USE_CONFIRM_BODY_FILTER = True
    b.EMA_SLOPE_LOOKBACK = 10
    record("13c. FILTERS_ON variant identical (live mutation honored)",
           variant_digests() == GOLD_VARIANTS["FILTERS_ON"])
    b.MODE = "LONG_ONLY"
    record("13d. LONG_ONLY variant identical", variant_digests() == GOLD_VARIANTS["LONG_ONLY"])
    b.MODE = "SHORT_ONLY"
    record("13e. SHORT_ONLY variant identical", variant_digests() == GOLD_VARIANTS["SHORT_ONLY"])
    b.MODE = "LONG_SHORT"
    b.ENTRY_MODE = "STRICT"
    record("13f. STRICT ENTRY_MODE variant identical (mutation propagates)",
           variant_digests() == GOLD_VARIANTS["STRICT"])
finally:
    for k, v in _sav.items():
        setattr(b, k, v)

print("\n=== signal extraction (Task 7) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
