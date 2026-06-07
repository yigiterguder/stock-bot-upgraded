"""Market-data cache read/write (data layer).

Extracted from stock_bot_1h.py (decomposition Task 8). Owns the per-symbol,
per-source on-disk candle cache and its freshness arithmetic:

  _cache_file             cache filename for (symbol, source)
  _load_cache             read + JSON-parse + schema-validate, else None
  _save_cache_atomic      tmp-write + os.replace (never leaves a torn file)
  _cache_last_age_seconds seconds since the last cached candle (UTC), or None
  _cache_is_fresh         within CACHE_FRESH_SECONDS and not flagged stale

Fail-closed: an unreadable / non-dict / schema-invalid cache loads as None, and
a missing/unparseable last timestamp or the on-disk ``stale`` flag makes the
cache non-fresh. Behavior is preserved verbatim. The CACHE_FRESH_SECONDS
threshold remains owned by stock_bot_1h and is read through a lazy handle at
call time; schema validation reuses data.validation. This module submits no
orders, imports no broker SDK, and is credential-free on import.
"""
import datetime
import json
import os

from data.validation import _validate_candles


def _bot():
    """Lazy handle to stock_bot_1h for the CACHE_FRESH_SECONDS threshold. Lazy
    import avoids a data<->bot cycle and keeps this module credential-free."""
    import stock_bot_1h as _b
    return _b


def _cache_file(symbol, source="yfinance"):
    # yfinance keeps the original filename for backward compatibility with
    # existing research caches; alpaca uses a separate file so the two sources
    # never overwrite each other's bars.
    if source == "alpaca":
        return f"cache_stock_1h_alpaca_{symbol}.json"
    return f"cache_stock_1h_{symbol}.json"


def _load_cache(symbol, source="yfinance"):
    cache_file = _cache_file(symbol, source)
    if not os.path.exists(cache_file):
        return None
    try:
        with open(cache_file) as f:
            payload = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"[DATA] cache_read_failed symbol={symbol} error={type(e).__name__}:{e}")
        return None

    if not isinstance(payload, dict) or not _validate_candles(payload.get("candles")):
        return None
    return payload


def _save_cache_atomic(symbol, payload, source="yfinance"):
    cache_file = _cache_file(symbol, source)
    tmp_file = cache_file + ".tmp"
    try:
        with open(tmp_file, "w") as f:
            json.dump(payload, f)
        os.replace(tmp_file, cache_file)
    except Exception as e:
        print(f"[DATA] cache_write_failed symbol={symbol} file={cache_file} error={type(e).__name__}:{e}")
        try:
            os.remove(tmp_file)
        except OSError:
            pass


def _cache_last_age_seconds(payload):
    """Seconds between now (UTC) and the last cached candle's timestamp.

    Returns None if the payload has no usable last_date.
    """
    candles = payload.get("candles") if isinstance(payload, dict) else None
    if not candles:
        return None
    last_date = candles[-1].get("date")
    if not last_date:
        return None
    try:
        last_dt = datetime.datetime.fromisoformat(last_date)
    except ValueError:
        return None
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=datetime.timezone.utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now - last_dt).total_seconds()


def _cache_is_fresh(payload):
    # `stale` is the on-disk JSON flag set when a previous refresh failed
    # and the bot returned the previously-cached candles. It's an
    # api_fetch_failed marker, NOT a signal-validity statement. Keeping
    # the dict key name preserves on-disk cache compatibility.
    CACHE_FRESH_SECONDS = _bot().CACHE_FRESH_SECONDS
    if payload.get("stale"):
        return False
    age = _cache_last_age_seconds(payload)
    if age is None:
        return False
    return age <= CACHE_FRESH_SECONDS
