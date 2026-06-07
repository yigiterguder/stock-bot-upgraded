"""Data layer extracted from stock_bot_1h.py during the monolith decomposition
(Task 8). Modules here own market-data fetching, cache read/write, and
dataframe validation:

  data.validation  _validate_candles                    (schema / ordering gate)
  data.cache       _cache_file, _load_cache, _save_cache_atomic,
                   _cache_last_age_seconds, _cache_is_fresh
  data.providers   get_data_client, _fetch_bars_yfinance, _fetch_bars_alpaca,
                   _record_data_health, data_is_entry_safe, fetch_candles

Contract for the whole package:
  * submits no orders and imports no execution/protection/order code,
  * never initializes the Alpaca TradingClient on import,
  * lazily builds the market-data client (and lazily imports yfinance / the
    Alpaca data SDK) only when a fetch is actually called, so importing this
    package — and the bot, analytics, and the pure verify_*.py suites — never
    requires credentials, and
  * fails closed on unknown / missing / empty / malformed / stale data.

The data-source and cache CONFIG constants and the per-run _DATA_HEALTH state
remain owned by stock_bot_1h (some are reassigned at runtime; _DATA_HEALTH is
mutated in place and inspected by tests); the moved functions reach them through
a thin lazy bot handle so behavior is preserved exactly and there is no import
cycle (stock_bot_1h imports this package to re-export these functions).
"""
