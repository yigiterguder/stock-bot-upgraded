"""Market-data providers + fetch orchestration (data layer).

Extracted from stock_bot_1h.py (decomposition Task 8). Owns the market-data
client, the per-source bar fetchers, the per-run data-health record, and the
cache-aware fetch orchestrator:

  get_data_client          lazily-built Alpaca StockHistoricalDataClient
  _fetch_bars_yfinance     1H bars from yfinance (research/offline)
  _fetch_bars_alpaca       1H bars from Alpaca Market Data (paper/live)
  _record_data_health      record fresh/degraded signal-data status for a symbol
  data_is_entry_safe       (ok, reason) fail-closed entry-data gate
  fetch_candles            cache hit -> else fetch -> validate -> cache; on any
                           empty/invalid/error result fall back to cache marked
                           NOT fresh (so new entries fail closed) or return None

Fail-closed everywhere: empty history, schema-invalid bars, and provider
errors never produce fresh data; they reuse the last-known cache (flagged
stale) for indicators/protection only, or return None. A non-alpaca data source
can never authorize live entries unless the explicit debug override is set.

Behavior is preserved verbatim. The Alpaca data SDK and yfinance are imported
LAZILY inside the fetchers, and the market-data client is built only when a
fetch runs, so importing this module never requires credentials and never
initializes a client. The data-source / cache CONFIG constants, the credentials,
the logging hook, and the _DATA_HEALTH dict remain owned by stock_bot_1h and are
reached through a thin lazy handle so the moved bodies stay identical and any
runtime reassignment (e.g. ALLOW_YFINANCE_EXECUTION_DATA) is honored exactly.

This module submits no orders and imports no execution/protection/order code.
"""
import datetime
import os

from data.cache import (
    _cache_file,
    _load_cache,
    _save_cache_atomic,
    _cache_last_age_seconds,
    _cache_is_fresh,
)
from data.validation import _validate_candles


def _bot():
    """Lazy handle to stock_bot_1h for the data-source / cache config constants,
    the Alpaca credentials, the log_data hook, and the _DATA_HEALTH dict. Lazy
    import avoids a data<->bot cycle and keeps this module credential-free on
    import (no client is built until a fetch is actually called)."""
    import stock_bot_1h as _b
    return _b


_data_client = None


def get_data_client():
    global _data_client
    if _data_client is None:
        _b = _bot()
        if not _b.ALPACA_API_KEY or not _b.ALPACA_API_SECRET:
            raise RuntimeError(
                "Alpaca credentials missing: set ALPACA_API_KEY and "
                "ALPACA_API_SECRET for market data."
            )
        from alpaca.data.historical import StockHistoricalDataClient
        _data_client = StockHistoricalDataClient(_b.ALPACA_API_KEY, _b.ALPACA_API_SECRET)
    return _data_client


def _record_data_health(symbol, *, fresh, reason, source, last_bar=None):
    _bot()._DATA_HEALTH[symbol] = {
        "fresh": bool(fresh),
        "reason": reason,
        "source": source,
        "last_bar": last_bar,
    }


def data_is_entry_safe(symbol):
    """(ok, reason) — whether this run has trustworthy signal data for symbol.

    Fail-closed: no health record (data never fetched) => not safe. Used to
    block NEW ENTRIES when the preferred source (Alpaca in paper/live) is
    unavailable or returned stale/incomplete data. It NEVER substitutes a
    different source for entries — a degraded fetch stays degraded.
    """
    _b = _bot()
    h = _b._DATA_HEALTH.get(symbol)
    if not h:
        return False, "no_data_health_record"
    if not h.get("fresh"):
        return False, h.get("reason", "data_not_fresh")
    # Live/paper entries MUST be generated from Alpaca Market Data. If the
    # signal data came from any other source (e.g. DATA_SOURCE misconfigured to
    # yfinance in execution mode), fail closed — unless the explicit debug
    # escape hatch is set. yfinance is a research feed only.
    if h.get("source") != "alpaca" and not _b.ALLOW_YFINANCE_EXECUTION_DATA:
        return False, f"entry_source_not_alpaca:{h.get('source')}"
    return True, ""


def _fetch_bars_yfinance(symbol):
    """Return a list of 1H candle dicts from yfinance, or [] if empty.

    Raises on network/library error (caller handles fallback). yfinance 1H
    bars are START-labeled; the last row may be the in-progress bar.
    """
    import yfinance as yf
    ticker = yf.Ticker(symbol)
    # yfinance caps 1h history at 730 days.
    hist = ticker.history(period="730d", interval="1h", auto_adjust=True)
    if hist is None or hist.empty:
        return []
    candles = []
    for idx, row in hist.iterrows():
        close_val = row["Close"]
        if any(v is None for v in [row["Open"], row["High"], row["Low"], close_val]):
            continue
        ts = idx.tz_convert("UTC") if idx.tzinfo is not None else idx.tz_localize("UTC")
        candles.append({
            "date": ts.isoformat(),
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(close_val),
            "volume": float(row["Volume"]) if "Volume" in hist.columns else 0.0,
        })
    return candles


def _fetch_bars_alpaca(symbol):
    """Return a list of 1H candle dicts from Alpaca Market Data, or [] if empty.

    Raises on network/API error (caller handles fallback). Alpaca 1H bars are
    START-labeled (timestamp = bar open), tz-aware UTC — the same convention as
    yfinance — so the downstream bar-close / freshness logic is unchanged. The
    in-progress (not-yet-closed) bar may be present as the last element; that is
    intentional and matches yfinance, and the main loop's walk-back selects the
    last fully-closed bar for signals. Adjustment.ALL gives split/dividend
    adjusted prices to match yfinance auto_adjust.
    """
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.data.enums import Adjustment, DataFeed
    _b = _bot()
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(days=_b.ALPACA_BARS_LOOKBACK_DAYS)
    feed = DataFeed.SIP if _b.ALPACA_DATA_FEED == "sip" else DataFeed.IEX
    req = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame(1, TimeFrameUnit.Hour),
        start=start,
        end=end,
        adjustment=Adjustment.ALL,
        feed=feed,
    )
    barset = get_data_client().get_stock_bars(req)
    bars = barset.data.get(symbol, []) if getattr(barset, "data", None) else []
    candles = []
    for bar in bars:
        ts = bar.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=datetime.timezone.utc)
        else:
            ts = ts.astimezone(datetime.timezone.utc)
        o, h, l, c = bar.open, bar.high, bar.low, bar.close
        if any(v is None for v in (o, h, l, c)):
            continue
        candles.append({
            "date": ts.isoformat(),
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
            "volume": float(getattr(bar, "volume", 0) or 0),
        })
    return candles


def fetch_candles(symbol, force_refresh=False, source=None):
    # `source` defaults to the global DATA_SOURCE (alpaca for paper/live).
    # Backtest entrypoints pass source="yfinance" to stay offline.
    #
    # Cache status names are about cache age vs CACHE_FRESH_SECONDS only; they
    # are NOT a statement about signal-candle validity (assess_signal_freshness)
    # nor about whether a fresh fetch succeeded (data_is_entry_safe).
    #   FRESH                      -> last cached bar within threshold
    #   CACHE_OLDER_THAN_THRESHOLD -> last cached bar older than threshold
    #   MISSING                    -> no cache file on disk
    _b = _bot()
    DATA_SOURCE = _b.DATA_SOURCE
    CACHE_FRESH_SECONDS = _b.CACHE_FRESH_SECONDS
    log_data = _b.log_data
    source = (source or DATA_SOURCE)
    cache_payload = _load_cache(symbol, source)
    if cache_payload is None:
        cache_status = "MISSING"
    elif _cache_is_fresh(cache_payload):
        cache_status = "FRESH"
    else:
        cache_status = "CACHE_OLDER_THAN_THRESHOLD"

    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    age_secs = _cache_last_age_seconds(cache_payload) if cache_payload is not None else None
    age_str = f"{age_secs:.0f}s" if age_secs is not None else "n/a"
    last_date = (
        cache_payload["candles"][-1].get("date")
        if cache_payload is not None and cache_payload.get("candles")
        else "n/a"
    )
    print(
        f"  [CACHE] {symbol} source={source} now_utc={now_utc} last_candle={last_date} "
        f"age={age_str} status={cache_status} force_refresh={force_refresh} "
        f"threshold={CACHE_FRESH_SECONDS}s"
    )

    if cache_status == "FRESH" and not force_refresh:
        log_data(symbol, "FRESH", "no", source=source, candles=len(cache_payload["candles"]))
        _record_data_health(symbol, fresh=True, reason="fresh_cache", source=source, last_bar=last_date)
        print(f"  Using cached data for {symbol}")
        return cache_payload["candles"]

    if force_refresh and cache_status == "FRESH":
        print(f"  [{symbol}] Force-refresh: pending order present, bypassing fresh cache.")

    try:
        if source == "alpaca":
            candles = _fetch_bars_alpaca(symbol)
        else:
            candles = _fetch_bars_yfinance(symbol)

        if not candles:
            # Empty response: fall back to last-known cache for indicators /
            # protection, but mark data UNFRESH so new entries fail closed.
            if cache_payload is not None:
                cache_payload["stale"] = True  # on-disk api_fetch_failed flag; keep key name for cache compat
                _save_cache_atomic(symbol, cache_payload, source)
                log_data(symbol, cache_status, "yes", source=source, api_result="empty_history",
                         api_fetch_failed="true", candles=len(cache_payload["candles"]))
                _record_data_health(symbol, fresh=False, reason="empty_history_used_cache", source=source,
                                    last_bar=last_date)
                print(f"  [{symbol}] Empty history from {source}. Using last-known cached data (refresh failed).")
                return cache_payload["candles"]
            log_data(symbol, "MISSING", "yes", source=source, api_result="empty_history")
            _record_data_health(symbol, fresh=False, reason="empty_history_no_cache", source=source)
            print(f"  [{symbol}] No data returned from {source}.")
            return None

        if not _validate_candles(candles):
            if cache_payload is not None:
                cache_payload["stale"] = True
                _save_cache_atomic(symbol, cache_payload, source)
                log_data(symbol, cache_status, "yes", source=source, api_result="invalid_data",
                         api_fetch_failed="true", candles=len(cache_payload["candles"]))
                _record_data_health(symbol, fresh=False, reason="invalid_data_used_cache", source=source,
                                    last_bar=last_date)
                print(f"  [{symbol}] {source} data failed validation. Using last-known cached data (refresh failed).")
                return cache_payload["candles"]
            log_data(symbol, "MISSING", "yes", source=source, api_result="invalid_data")
            _record_data_health(symbol, fresh=False, reason="invalid_data_no_cache", source=source)
            print(f"  [{symbol}] {source} data failed validation.")
            return None

        new_payload = {
            "symbol": symbol,
            "source": source,
            "timeframe": "1h",
            "last_api_success_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "stale": False,
            "candles": candles,
        }
        _save_cache_atomic(symbol, new_payload, source)
        log_data(symbol, cache_status, "yes", source=source, api_result="ok", candles=len(candles))
        _record_data_health(symbol, fresh=True, reason="fetched", source=source,
                            last_bar=candles[-1].get("date"))
        print(f"  Cached {len(candles)} candles to {os.path.abspath(_cache_file(symbol, source))}")
        return candles

    except Exception as e:
        err = f"{type(e).__name__}:{e}"
        if cache_payload is not None:
            cache_payload["stale"] = True
            _save_cache_atomic(symbol, cache_payload, source)
            log_data(symbol, cache_status, "yes", source=source, api_result="network_error",
                     error=err, api_fetch_failed="true", candles=len(cache_payload["candles"]))
            _record_data_health(symbol, fresh=False, reason=f"fetch_error_used_cache:{type(e).__name__}",
                                source=source, last_bar=last_date)
            print(f"  [{symbol}] {source} error: {e}. Using last-known cached data (refresh failed).")
            return cache_payload["candles"]

        log_data(symbol, "MISSING", "yes", source=source, api_result="network_error", error=err)
        _record_data_health(symbol, fresh=False, reason=f"fetch_error_no_cache:{type(e).__name__}", source=source)
        print(f"  [{symbol}] {source} error: {e}")
        return None
