"""Per-trade position SIZING (risk layer).

Extracted from stock_bot_1h.py (decomposition — Task 6). Owns the pure
risk-based quantity sizing and the config-driven tier size multiplier:

  - calculate_safe_qty   risk-per-trade qty with min-stop, buying-power, and
                         per-position notional caps applied (pure)
  - _tier_size_mult      config-driven size multiplier for a setup rank (pure)

Behavior is preserved verbatim. The only dependencies are configuration
constants and the ``_cfg`` accessor, all imported from ``bot_config`` (the
config seam). bot_config reads strategy_config.json only — it never imports the
trading bot, the Alpaca SDK, or any credentials — so importing this module is
side-effect free and there is no import cycle (stock_bot_1h imports this module
to re-export these functions).

This module submits no orders and touches no broker client.
"""
import math

# Config seam. Same source-of-truth the bot binds these from, so the default
# arguments and tier lookups resolve to identical values after extraction.
from bot_config import (
    RISK_PER_TRADE, MAX_POSITION_PCT, MIN_STOP_PCT,
    B_TIER_SIZE_MULT, _cfg,
)


def calculate_safe_qty(equity, buying_power, entry_price, stop_price,
                       risk_pct=RISK_PER_TRADE,
                       max_position_pct=MAX_POSITION_PCT,
                       min_stop_pct=MIN_STOP_PCT):
    """
    Risk bazlı qty hesaplar ama ayrıca:
    - minimum stop distance uygular
    - buying power cap uygular
    - tek pozisyon notional cap uygular
    """
    if equity <= 0 or entry_price <= 0:
        return 0, 0.0, 0.0, 0.0

    raw_stop_distance = abs(entry_price - stop_price)
    min_stop_distance = entry_price * min_stop_pct
    stop_distance = max(raw_stop_distance, min_stop_distance)

    if stop_distance <= 0:
        return 0, 0.0, 0.0, 0.0

    risk_amount = equity * risk_pct
    raw_qty = risk_amount / stop_distance
    qty = math.floor(raw_qty)

    # tek trade için equity cap
    max_notional_by_equity = equity * max_position_pct
    max_qty_by_equity_cap = math.floor(max_notional_by_equity / entry_price)

    # buying power cap
    max_qty_by_bp = math.floor(buying_power / entry_price) if buying_power > 0 else 0

    qty = min(qty, max_qty_by_equity_cap, max_qty_by_bp)

    if qty < 1:
        return 0, risk_amount, stop_distance, 0.0

    final_notional = qty * entry_price

    if final_notional > equity * max_position_pct:
        print(f"[SIZE BLOCK] notional too big: {final_notional}")
        return 0, risk_amount, stop_distance, 0.0

    return qty, risk_amount, stop_distance, final_notional


def _tier_size_mult(rank):
    """Return the size multiplier for a setup rank, config-driven.

    Defaults:
      A -> 1.0
      B -> B_TIER_SIZE_MULT       (preserves pre-v2 behavior)
      C -> continuation_size_mult (default 0.5)
    """
    if rank == "A":
        return _cfg("execution", "tier_size_mult_a", 1.0)
    if rank == "B":
        return _cfg("execution", "tier_size_mult_b", B_TIER_SIZE_MULT)
    if rank == "C":
        return _cfg("execution", "tier_size_mult_c",
                    _cfg("execution", "continuation_size_mult", 0.5))
    return 1.0
