"""Configuration seam — single source of truth for strategy_config.json.

Stage 0 of the decomposition: the config loader (`_load_strategy_config`), the
`_cfg` accessor, the parsed `_CFG` dict, and every config-derived constant are
extracted here so that future modules (state/, strategy/, risk/, execution/)
can import configuration WITHOUT importing the trading bot. That breaks the
circular-import problem the monolith would otherwise create (the `_cfg`
accessor was referenced 51x inside stock_bot_1h.py).

Behavior-preserving: the loader, defaults, and resolved values are byte-for-byte
identical to the prior in-bot definitions. stock_bot_1h.py imports and
re-exports every name below, so all existing internal references and the 8
external importers keep working unchanged.

This module performs NO trading, NO order I/O, and imports only `json` and the
pure `live_gates` helper (for trading-mode parsing) — so it is import-safe.
"""
from __future__ import annotations

import json

import live_gates  # pure, broker-free; no dependency back on the bot


# ---- strategy_config.json loader -----------------------------------------
# All NEW behavior (post-v1) reads through _cfg(). When strategy_config.json
# is absent or missing a key, _cfg() returns the supplied default - which is
# always the pre-config-loader value, so the bot's behavior is identical to
# before the file existed.
def _load_strategy_config(path="strategy_config.json"):
    """Load strategy_config.json. Live trading must never crash on a bad
    config: every failure mode degrades to built-in defaults with a clear
    log line that distinguishes:
      - file not present
      - JSON malformed
      - file unreadable (permissions, IO)
      - root not an object
      - any other unexpected failure
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"[CFG] {path} not found - using built-in defaults")
        return {}
    except json.JSONDecodeError as e:
        print(
            f"[CFG WARN] {path} malformed JSON at line {e.lineno} "
            f"col {e.colno}: {e.msg} - using built-in defaults"
        )
        return {}
    except (OSError, UnicodeDecodeError) as e:
        print(
            f"[CFG WARN] {path} unreadable ({type(e).__name__}:{e}) "
            f"- using built-in defaults"
        )
        return {}
    except Exception as e:
        print(
            f"[CFG WARN] {path} load failed ({type(e).__name__}:{e}) "
            f"- using built-in defaults"
        )
        return {}

    if not isinstance(data, dict):
        print(
            f"[CFG WARN] {path} root is {type(data).__name__}, expected object "
            f"- using built-in defaults"
        )
        return {}
    return data


_CFG = _load_strategy_config()


def _cfg(section, key, default):
    sec = _CFG.get(section)
    if not isinstance(sec, dict):
        return default
    val = sec.get(key, default)
    return val if val is not None else default


# ---- identity ------------------------------------------------------------
STRATEGY_VERSION = "STOCK_1H_V1"

# ---- live safety gates / trading mode ------------------------------------
# All read from strategy_config.json -> live_gates{} so the config file is the
# single source of truth. go_live stays False unless config sets it True (and
# even then the readiness gate must pass).
GO_LIVE = bool(_cfg("live_gates", "go_live", False))

# Trading mode (paper | shadow_live | micro_live | live). An unknown/missing
# value degrades to "paper" (no real orders) via live_gates.parse_mode. The
# parse warnings are surfaced by the bot at startup (it imports _MODE_WARNINGS).
TRADING_MODE, _MODE_WARNINGS = live_gates.parse_mode(_CFG.get("mode", "paper"))

MIN_TRADES_BEFORE_LIVE = _cfg("live_gates", "min_trades_before_live", 50)
MIN_EXPECTANCY_R_BEFORE_LIVE = _cfg("live_gates", "min_expectancy_r_before_live", 0.05)
MAX_BACKTEST_DD_BEFORE_LIVE = _cfg("live_gates", "max_backtest_dd_before_live", 8.0)

# ---- risk ----------------------------------------------------------------
MAX_TOTAL_RISK = _cfg("risk", "max_total_risk", 0.03)
MAX_DAILY_DRAWDOWN_PCT = _cfg("risk", "max_daily_drawdown_pct", 0.03)   # gün içinde bu kadar düşerse trade yok
LIVE_RISK_MULTIPLIER = _cfg("risk", "live_risk_multiplier", 0.25)       # live ilk aşama risk çarpanı
RISK_PER_TRADE = _cfg("risk", "risk_per_trade", 0.005)
MAX_POSITION_PCT = _cfg("risk", "max_position_pct", 0.20)          # tek trade en fazla equity'nin %20'si
MAX_TOTAL_EXPOSURE_PCT = _cfg("risk", "max_total_exposure_pct", 0.60)  # toplam açık exposure
MIN_STOP_PCT = _cfg("risk", "min_stop_pct", 0.005)                # minimum stop mesafesi = fiyatın %0.5'i

# ---- ATR -----------------------------------------------------------------
ATR_PERIOD = int(_cfg("atr", "atr_period", 14))
STOP_LOSS_ATR_MULT = _cfg("atr", "sl_atr_mult", 1.5)
TAKE_PROFIT_ATR_MULT = _cfg("atr", "tp_atr_mult", 2.0)

# ---- execution -----------------------------------------------------------
SLIPPAGE_PCT = _cfg("execution", "slippage_pct", 0.0005)
MIN_SLIPPAGE = _cfg("execution", "min_slippage", 0.01)
MAX_ENTRY_DRIFT_PCT = _cfg("execution", "max_entry_drift_pct", 0.01)
MAX_ENTRY_DRIFT_ATR = _cfg("execution", "max_entry_drift_atr", 0.75)
MAX_PENDING_AGE_HOURS = _cfg("execution", "max_pending_age_hours", 6)
B_TIER_SIZE_MULT = _cfg(
    "execution",
    "b_tier_size_mult",
    _cfg("execution", "tier_size_mult_b", 0.25),
)
B_TIER_TRADE_ENABLED = bool(_cfg("execution", "b_tier_trade_enabled", False))

# ---- filters -------------------------------------------------------------
USE_EMA_SLOPE_FILTER = bool(_cfg("filters", "use_ema_slope_filter", True))
EMA_SLOPE_LOOKBACK = int(_cfg("filters", "ema_slope_lookback", 3))
USE_EMA_RETEST_FILTER = bool(_cfg("filters", "use_ema_retest_filter", False))
RSI_BUY_LOW = _cfg("filters", "rsi_buy_low", 30.0)
RSI_BUY_HIGH = _cfg("filters", "rsi_buy_high", 75.0)
RSI_SELL_LOW = _cfg("filters", "rsi_sell_low", 25.0)
RSI_SELL_HIGH = _cfg("filters", "rsi_sell_high", 70.0)
EARLY_EXIT_RSI_BUY = _cfg("filters", "early_exit_rsi_buy", -1)
EARLY_EXIT_RSI_SELL = _cfg("filters", "early_exit_rsi_sell", 999)

# ---- trading universe (symbols) ------------------------------------------
# Single source of truth for the trading universe. Resolved (disjoint,
# fail-closed) by live_gates from strategy_config.json -> symbols{}. The
# hardcoded BATCH_SYMBOLS / BATCH_SYMBOLS_INACTIVE / BATCH_SYMBOLS_ALL lists in
# stock_bot_1h.py were removed as decision authorities in favor of these.
#   TRADE_SYMBOLS    -- eligible for NEW entries (per-symbol readiness/rank/
#                       risk gates still apply; eligibility != permission)
#   WATCH_SYMBOLS    -- evaluated/logged only, never new entries
#   DISABLED_SYMBOLS -- skipped unless live broker/pending state needs managing
# An absent symbol is in none of these (fail closed): never an entry/watch
# candidate; only managed if it carries real broker/pending state.
_UNIVERSE = live_gates.resolve_universe(_CFG)
TRADE_SYMBOLS = _UNIVERSE["trade"]
WATCH_SYMBOLS = _UNIVERSE["watch"]
DISABLED_SYMBOLS = _UNIVERSE["disabled"]
# Default evaluated universe for backtest/research helpers ONLY (trade + watch).
# The LIVE managed set is resolved at run time from config + broker/pending
# state via live_gates.managed_universe(); this constant is never the live
# entry authority.
CONFIGURED_SYMBOLS = sorted(set(TRADE_SYMBOLS) | set(WATCH_SYMBOLS))
