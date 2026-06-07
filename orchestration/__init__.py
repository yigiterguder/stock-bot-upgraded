"""Orchestration layer extracted from stock_bot_1h.py during the monolith
decomposition (Task 9). Modules here own MAIN-LOOP HELPER logic — the glue the
run loop calls — and nothing else:

  orchestration.safety_flow   apply_recent_safety_stop_cooldown,
                              manage_stop_only_take_profit
  orchestration.symbol_flow   prescan_symbol (per-symbol position/order fetch,
                              safety sweep, and setup-rank snapshot)
  orchestration.entry_flow    fill_pending_paper_order (queued -> validated ->
                              sized -> broker bracket submit -> verify)

These modules only COORDINATE the already-extracted strategy / data / risk /
execution / protection layers; they introduce no new strategy, risk, data, or
execution behavior. Every broker / data / signal / risk / protection dependency
remains owned by stock_bot_1h and is reached through a thin lazy bot handle,
bound per call so the moved bodies stay verbatim and any monkeypatching is
honored. Importing this package never initializes Alpaca, requires no
credentials, and there is no import cycle (stock_bot_1h imports it to
re-export). Unknown / dirty / stale / untrusted states stay fail-closed exactly
as before, and the live-order gate still lives in the (unchanged) execution
layer, so GO_LIVE=False blocks every real order.
"""
