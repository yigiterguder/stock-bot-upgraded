# Project status

Status snapshot of the 1h stock bot. This file is **descriptive only** — it
changes no behavior. The machine-checkable facts below are verified against the
live config and the repo by `verify_docs_status.py`, so they cannot silently
drift from reality.

## Current state

- **Live verdict: LIVE BLOCKED** — the bot is paper-only and real-money orders
  are refused. `run_analysis.py` prints this verdict each run.
- **GO_LIVE=False** (`strategy_config.json` → `live_gates.go_live`).
- **mode=paper** (`strategy_config.json` → `mode`).
- **B-tier disabled** — `b_tier_trade_enabled=false`; B-tier setups are
  signal-tracked only and can never become executable.
- **risk_per_trade=0.005** (0.5% of equity per trade).
- **stock_bot_1h.py line count: 3927**
- **verify scripts: 34** (`verify_*.py` in the repo root).

These are not aspirational targets — they are the values currently in
`strategy_config.json` and the repo. If you change the config or the file, update
this section (and `verify_docs_status.py` will tell you when it is stale).

## Package layout

The former monolith has been decomposed into focused packages. Each package is
import-safe (no Alpaca client is constructed and no credentials are required at
import time) and submits no orders on import.

| Package | Responsibility |
|---------|----------------|
| `data/` | market-data providers, on-disk cache, dataframe validation |
| `strategy/` | indicators, signal generation, setup ranking |
| `risk/` | position sizing, exposure / account-state caps |
| `execution/` | Alpaca order submission + protection / reconciliation |
| `orchestration/` | run-loop helpers (entry flow, safety flow, per-symbol flow) |
| `state/` | on-disk artifact writers (journal, latest_signal, paper_state) |

Supporting top-level modules: `stock_bot_1h.py` (run loop + entrypoints),
`bot_config.py` (config single-source-of-truth), `live_gates.py` (pure
trading-mode / readiness / universe gates), `signal_status.py` (final-decision
classifier), and `analysis/` (offline analytics + readiness report).

## Commands

- **Paper bot (normal run):** `python stock_bot_1h.py`
- **Readiness report:** `python run_analysis.py` — regenerates `reports/` and
  prints the `LIVE READY` / `LIVE BLOCKED` verdict (currently **LIVE BLOCKED**).
- **Post-change safety checks:** run the `verify_*.py` scripts (stdlib-only,
  credential-free, each exits `0` when all checks pass). Run them after any code
  change.

## Going live is NOT permitted until ALL of these hold

Live trading stays blocked (fail-closed) until every one of the following is
satisfied — the thresholds are enforced by `live_gates.py` from
`strategy_config.json`:

1. **100+ closed paper trades** (`min_trades_before_live=100`).
2. **Positive expectancy R** (`min_expectancy_r_before_live=0.1`, i.e. > 0).
3. **Profit factor ≥ 1.25** (`min_profit_factor_before_live=1.25`).
4. **Acceptable drawdown** (`max_backtest_dd_before_live=8.0`%).
5. **Clean broker/local account state** (`require_no_dirty_account_state`).
6. **No unprotected positions** (`require_no_unprotected_positions`).
7. **No broker/local mismatch** — untracked broker positions are managed for
   protection only and block new entries; they are never traded.
8. **Fresh readiness report** (`require_fresh_readiness_report`).
9. **All `verify_*.py` tests passing.**

Even when all of the above pass, real orders also require the operator to
explicitly set `go_live=true` (and a real-order `mode`) in
`strategy_config.json`. Until then the bot is **paper-only**.

## Safe operation

1. **`python stock_bot_1h.py`** — run the paper bot.
2. **`python run_analysis.py`** — check readiness (expect **LIVE BLOCKED**).
3. **Run all `verify_*.py`** after any code change, before relying on the bot.
