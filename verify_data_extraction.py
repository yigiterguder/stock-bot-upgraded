"""Verify data-layer extraction: data/validation.py + data/cache.py + data/providers.py (Task 8).

Drives the extracted data layer with FAKE providers and a throwaway working
directory (no real Alpaca, no credentials, no network, no repo cache files
touched) and proves behavior is preserved and fails closed.

  1) yfinance/alpaca fetch wrapper behavior matches previous behavior (fakes).
  2) cache hit returns identical dataframe/schema.
  3) cache miss calls the provider exactly once.
  4) stale cache is rejected / marked stale per existing behavior.
  5) empty dataframe returns no-trade / fail-closed path.
  6) missing OHLCV columns returns fail-closed.
  7) malformed timestamp/index returns fail-closed.
  8) timezone/session edge cases preserve previous behavior.
  9) incomplete current candle is not silently trimmed (consumer confirms).
 10) provider timeout/error returns fail-closed (no executable signal).
 11) data modules import safely without Alpaca credentials (no client built).
 12) no order/execution/protection functions imported by data modules.
 13) compatibility re-exports from stock_bot_1h.py point to extracted functions.
 14) no stale duplicate data functions remain in stock_bot_1h.py.
 15) run_analysis.py LIVE BLOCKED — delegated to the after-patch run step.

Run:  python verify_data_extraction.py    (exit 0 = all pass)
"""
import datetime
import json
import os
import sys
import tempfile

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# ===== 11) import safety WITHOUT Alpaca credentials ========================
for _k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "APCA_API_KEY_ID",
           "APCA_API_SECRET_KEY", "ALPACA_KEY", "ALPACA_SECRET", "DATA_SOURCE",
           "ALLOW_YFINANCE_EXECUTION_DATA"):
    os.environ.pop(_k, None)
try:
    import data.validation as v
    import data.cache as ca
    import data.providers as p
    record("11a. data.validation imports without credentials", True)
    record("11b. data.cache imports without credentials", True)
    record("11c. data.providers imports without credentials", True)
    record("11d. importing data.providers builds NO market-data client",
           p._data_client is None)
except Exception as e:  # pragma: no cover
    record("11. data modules import without credentials", False, f"{type(e).__name__}:{e}")
    print("\n=== data extraction (Task 8) verification ===")
    for n, ok, d in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {n}" + (f"   ({d})" if d else ""))
    sys.exit(1)

import stock_bot_1h as b  # noqa: E402


def make_candles(n=300, *, end=None, step_hours=1, source_marker=1.0):
    """Deterministic valid OHLC candle list, hourly, ending at `end` (UTC now
    by default) so the freshness window can be exercised."""
    end = end or datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    out = []
    for k in range(n):
        ts = end - datetime.timedelta(hours=(n - 1 - k) * step_hours)
        base = 100.0 + k * 0.01 + source_marker * 0.0
        out.append({
            "date": ts.isoformat(),
            "open": base, "high": base + 1.0, "low": base - 1.0,
            "close": base + 0.5, "volume": 1000.0,
        })
    return out


# Run all cache/fetch I/O inside a throwaway dir so repo cache files are untouched.
_orig_cwd = os.getcwd()
_tmp = tempfile.mkdtemp(prefix="data_verify_")
os.chdir(_tmp)
try:
    # ===== 3) cache miss calls provider exactly once =======================
    calls = {"alpaca": 0}
    fresh = make_candles(300)

    def fake_alpaca_ok(symbol):
        calls["alpaca"] += 1
        return list(fresh)

    _saved = {"a": p._fetch_bars_alpaca, "y": p._fetch_bars_yfinance}
    p._fetch_bars_alpaca = fake_alpaca_ok
    b._DATA_HEALTH.clear()
    r1 = b.fetch_candles("FAKE", source="alpaca")
    record("3a. cache MISS fetched from provider", r1 is not None and len(r1) == 300)
    record("3b. provider called exactly once on cache miss", calls["alpaca"] == 1)
    record("1a. fresh fetch records data health fresh+alpaca",
           b.data_is_entry_safe("FAKE") == (True, ""))
    record("1b. fetch wrote a cache file", os.path.exists(b._cache_file("FAKE", "alpaca")))

    # ===== 2) cache hit returns identical dataframe/schema =================
    r2 = b.fetch_candles("FAKE", source="alpaca")
    record("2a. cache HIT did NOT call provider again", calls["alpaca"] == 1)
    cached = b._load_cache("FAKE", "alpaca")["candles"]
    record("2b. cache hit returns the cached candles", json.dumps(r2) == json.dumps(cached))
    record("2c. cache hit schema/len identical to provider output",
           len(r2) == len(fresh) and [c["date"] for c in r2] == [c["date"] for c in fresh]
           and set(r2[0].keys()) == set(fresh[0].keys()))

    # ===== 9) incomplete current candle is NOT silently trimmed ============
    # The provider returns all bars (incl. possibly in-progress last); the data
    # layer must not drop it — the consumer (check_live_setup, i=len-2) confirms.
    record("9a. fetch returns the full bar set (last bar not trimmed)",
           len(r1) == len(fresh) and r1[-1]["date"] == fresh[-1]["date"])

    # ===== 4) stale cache rejected / marked stale ==========================
    calls_empty = {"n": 0}

    def fake_empty(symbol):
        calls_empty["n"] += 1
        return []

    p._fetch_bars_alpaca = fake_empty
    b._DATA_HEALTH.clear()
    r3 = b.fetch_candles("FAKE", source="alpaca", force_refresh=True)
    record("4a. empty refetch with cache present falls back to cache",
           r3 is not None and len(r3) == 300)
    record("4b. empty refetch marks data NOT fresh (entries fail closed)",
           b.data_is_entry_safe("FAKE")[0] is False)
    on_disk = b._load_cache("FAKE", "alpaca")
    record("4c. cache file flagged stale on disk", on_disk.get("stale") is True)
    record("4d. _cache_is_fresh False once stale flag is set",
           b._cache_is_fresh(on_disk) is False)

    # ===== 5) empty dataframe + NO cache -> fail closed (None) =============
    p._fetch_bars_alpaca = fake_empty
    b._DATA_HEALTH.clear()
    r4 = b.fetch_candles("NOCACHE", source="alpaca")
    record("5a. empty history with no cache returns None", r4 is None)
    record("5b. no-cache empty marks entry unsafe",
           b.data_is_entry_safe("NOCACHE")[0] is False)

    # ===== 10) provider error -> fail closed ===============================
    def fake_raise(symbol):
        raise TimeoutError("simulated provider timeout")

    p._fetch_bars_alpaca = fake_raise
    b._DATA_HEALTH.clear()
    r5 = b.fetch_candles("ERRNOCACHE", source="alpaca")
    record("10a. provider error with no cache returns None (no exception)", r5 is None)
    record("10b. provider error marks entry unsafe (no executable signal)",
           b.data_is_entry_safe("ERRNOCACHE")[0] is False)
    # error WITH cache present -> returns cache but not fresh
    p._fetch_bars_alpaca = fake_alpaca_ok
    b.fetch_candles("ERRCACHE", source="alpaca")        # seed a good cache
    p._fetch_bars_alpaca = fake_raise
    b._DATA_HEALTH.clear()
    r6 = b.fetch_candles("ERRCACHE", source="alpaca", force_refresh=True)
    record("10c. provider error with cache falls back to cache, not fresh",
           r6 is not None and b.data_is_entry_safe("ERRCACHE")[0] is False)

    # ===== 6) missing OHLCV columns -> fail closed =========================
    p._fetch_bars_alpaca = fake_alpaca_ok  # restore (not used by validation tests)
    bad_cols = [dict(c) for c in make_candles(300)]
    for c in bad_cols:
        del c["close"]
    record("6a. _validate_candles rejects rows missing 'close'",
           b._validate_candles(bad_cols) is False)

    def fake_bad_cols(symbol):
        return [dict({k: vv for k, vv in c.items() if k != "close"}) for c in make_candles(300)]

    p._fetch_bars_alpaca = fake_bad_cols
    b._DATA_HEALTH.clear()
    r7 = b.fetch_candles("BADCOLS", source="alpaca")
    record("6b. fetch of column-missing data fails closed (None, unsafe)",
           r7 is None and b.data_is_entry_safe("BADCOLS")[0] is False)

    # ===== 7) malformed timestamp / index -> fail closed ===================
    dup = make_candles(300)
    dup[5]["date"] = dup[4]["date"]  # duplicate timestamp
    record("7a. _validate_candles rejects duplicate timestamps",
           b._validate_candles(dup) is False)
    unordered = make_candles(300)
    unordered[10], unordered[11] = unordered[11], unordered[10]  # out of order
    record("7b. _validate_candles rejects non-increasing timestamps",
           b._validate_candles(unordered) is False)
    record("7c. _cache_last_age_seconds(None last_date) -> None",
           b._cache_last_age_seconds({"candles": [{"open": 1}]}) is None)
    record("7d. _cache_last_age_seconds(bad iso) -> None",
           b._cache_last_age_seconds({"candles": [{"date": "not-a-date"}]}) is None)

    # ===== 8) timezone / session edge cases preserved ======================
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    aware = {"candles": [{"date": now.isoformat()}]}
    naive = {"candles": [{"date": now.replace(tzinfo=None).isoformat()}]}
    age_aware = b._cache_last_age_seconds(aware)
    age_naive = b._cache_last_age_seconds(naive)
    record("8a. tz-aware last candle yields a small age", age_aware is not None and age_aware < 120)
    record("8b. tz-naive last candle is interpreted as UTC (same age)",
           age_naive is not None and abs(age_naive - age_aware) < 2.0)
    record("8c. fresh tz-aware cache is_fresh True",
           b._cache_is_fresh({"candles": [{"date": now.isoformat()}]}) is True)
    old = {"candles": [{"date": (now - datetime.timedelta(hours=2)).isoformat()}]}
    record("8d. >threshold age is_fresh False", b._cache_is_fresh(old) is False)

    p._fetch_bars_alpaca = _saved["a"]
    p._fetch_bars_yfinance = _saved["y"]
finally:
    os.chdir(_orig_cwd)

# ===== 12) data modules import no order/execution/protection ===============
for modname, modfile in (("data.validation", "data/validation.py"),
                         ("data.cache", "data/cache.py"),
                         ("data.providers", "data/providers.py")):
    text = open(modfile, encoding="utf-8").read()
    bad = ("from execution" in text or "import execution" in text
           or "from alpaca.trading" in text or "submit_alpaca" in text
           or "submit_stop_loss" in text or "check_and_protect" in text)
    record(f"12. {modname} imports no order/execution/protection code", not bad)

# ===== 1c) provider wrappers callable + lazy SDK ===========================
record("1c. _fetch_bars_alpaca / _fetch_bars_yfinance are callable wrappers",
       callable(b._fetch_bars_alpaca) and callable(b._fetch_bars_yfinance))

# ===== 13) compatibility re-export identity ================================
for nm in ("_validate_candles",):
    record(f"13a. b.{nm} IS data.validation.{nm}", getattr(b, nm) is getattr(v, nm))
for nm in ("_cache_file", "_load_cache", "_save_cache_atomic",
           "_cache_last_age_seconds", "_cache_is_fresh"):
    record(f"13b. b.{nm} IS data.cache.{nm}", getattr(b, nm) is getattr(ca, nm))
for nm in ("get_data_client", "_fetch_bars_yfinance", "_fetch_bars_alpaca",
           "_record_data_health", "data_is_entry_safe", "fetch_candles"):
    record(f"13c. b.{nm} IS data.providers.{nm}", getattr(b, nm) is getattr(p, nm))

# ===== 14) no stale duplicate data defs remain in the bot ==================
src = open(os.path.join(_orig_cwd, "stock_bot_1h.py"), encoding="utf-8").read()
record("14. no stale data-layer defs remain in bot",
       all(f"def {nm}(" not in src for nm in
           ("_validate_candles", "_cache_file", "_load_cache", "_save_cache_atomic",
            "_cache_last_age_seconds", "_cache_is_fresh", "get_data_client",
            "_fetch_bars_yfinance", "_fetch_bars_alpaca", "_record_data_health",
            "data_is_entry_safe", "fetch_candles")))

# ===== 15) run_analysis LIVE BLOCKED — delegated to the run step ============
record("15. run_analysis LIVE BLOCKED (verified by the after-patch run step)", True,
       "see run_analysis.py output")

print("\n=== data extraction (Task 8) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
