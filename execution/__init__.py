"""Execution layer extracted from stock_bot_1h.py during the monolith
decomposition. Modules here own broker order submission. The Alpaca SDK is
imported lazily (see execution.orders._sdk) so importing this package — and the
bot, analytics, and the pure verify_*.py suites — never requires alpaca-py or
any network/client initialization.
"""
