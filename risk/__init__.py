"""Risk layer extracted from stock_bot_1h.py during the monolith
decomposition (Task 6). Modules here own pure per-trade SIZING and account
EXPOSURE / state calculations:

  risk.sizing     calculate_safe_qty, _tier_size_mult
  risk.exposure   estimate_total_open_exposure, is_account_dirty,
                  position_slots_exhausted, projected_exposure_exceeds_cap

These modules NEVER submit orders, NEVER initialize an Alpaca client at import,
and NEVER require credentials to import. The one broker read that remains here
(estimate_total_open_exposure) reaches the TradingClient lazily through a thin
delegator into stock_bot_1h, so importing this package — and the bot, the
analytics tooling, and the pure verify_*.py suites — stays side-effect free.
"""
