# 1h Stock Bot

A 1-hour timeframe stock trading bot (paper by default) with broker-side OCO
bracket orders on Alpaca, a fail-closed live-readiness gate, and an offline
analytics/readiness pipeline.

> **Safety:** the bot ships **paper-only**. Real-money orders are blocked unless
> the trading mode permits them *and* the `go_live` switch in
> `strategy_config.json` is explicitly `true` *and* the readiness gate passes.
> Importing any module never places an order or contacts the broker.

## Layout

The monolith has been decomposed into focused, import-safe packages (see
[`PROJECT_STATUS.md`](PROJECT_STATUS.md) for the full status snapshot).

| Path | Responsibility |
|------|----------------|
| `stock_bot_1h.py` | run loop + entrypoints; re-exports the extracted layers |
| `bot_config.py` | single source of truth for `strategy_config.json` (config seam) |
| `live_gates.py` | pure, broker-free trading-mode + readiness + symbol-universe gates |
| `signal_status.py` | pure final-decision classifier for `latest_signal` |
| `data/` | market-data providers, on-disk cache, dataframe validation |
| `strategy/` | indicators, signal generation, setup ranking |
| `risk/` | position sizing, exposure / account-state caps |
| `execution/` | Alpaca order submission (market / bracket / stop) + protection/reconciliation — lazy SDK |
| `orchestration/` | run-loop helpers (entry flow, safety flow, per-symbol flow) |
| `state/` | on-disk artifact writers (journal, latest_signal, paper_state) |
| `analysis/` | offline analytics, MAE/MFE, live-readiness report (`run_analysis.py`) |
| `strategy_config.json` | tunable parameters + trading universe (`trade`/`watch`/`disabled` symbols) |

## Safe operation

1. **`python stock_bot_1h.py`** — run the paper bot (paper-only; **GO_LIVE=False**, **mode=paper**).
2. **`python run_analysis.py`** — regenerate the readiness report (currently **LIVE BLOCKED**).
3. **Run all `verify_*.py`** after any code change, before relying on the bot.

Going live is not permitted until 100+ closed paper trades, positive expectancy
R, profit factor ≥ 1.25, acceptable drawdown, a clean broker/local account with
no unprotected positions or broker/local mismatch, a fresh readiness report, and
all `verify_*.py` passing — and even then only with an explicit `go_live=true`.
See [`PROJECT_STATUS.md`](PROJECT_STATUS.md).

## Install

```
python -m venv .venv
. .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Importing the bot and the pure config/gate modules requires **no API credentials
and no network**: the Alpaca `TradingClient`/data client are constructed lazily
inside `get_trading_client()` / `get_data_client()`, and the order-submission SDK
classes are imported lazily inside `execution/orders.py`. To actually trade
(paper or live) set `ALPACA_API_KEY` / `ALPACA_API_SECRET` in the environment.

## Smoke test

After `pip install -r requirements.txt`, confirm a clean checkout is healthy by
running the four pure suites (no credentials/network needed):

```
python verify_config_ssot.py
python verify_live_gates.py
python verify_project_stage.py
python verify_stage_status_consistency.py
```

Each prints a `[PASS]/[FAIL]` line per check and exits `0` when all pass.

### Full verification

To run every check (extraction parity, trading-universe SSOT, order submission,
readiness, analytics) plus regenerate the readiness report:

```
python verify_testability.py            # import-safety + dependency manifest
python verify_trading_universe.py       # symbols come from config, fail-closed
python verify_orders_extraction.py      # order submission (fake TradingClient)
python run_analysis.py                  # regenerates reports/, prints LIVE BLOCKED until ready
```

The other `verify_*.py` scripts in the repo root follow the same convention
(stdlib-only, exit `0` on success) and can be run the same way.

## AI relay

The **AI relay** (`ai_relay/`) is a local, fail-closed subsystem that lets
**Claude Code** (the implementer) hand a finished change to an **OpenAI** model
for a GREEN / YELLOW / RED review, or have it propose the next small, safe task —
*without* ever touching trading, config, risk, order, broker, live, account-mode,
or readiness behaviour. Claude Code stays the only implementer, OpenAI only ever
produces text, and **Anthropic is never called**.

Basic usage (cost-safe by default — a bare run is a free DRY-RUN that makes no
OpenAI call and needs no API key):

```
python ai_relay/relay_pipeline.py            # run the full relay (free DRY-RUN)
python ai_relay/relay_pipeline.py --real     # billed: needs OPENAI_API_KEY, prompts to type REAL
python ai_relay/relay_operator.py status     # read-only: STOP.lock + task files + latest status
python ai_relay/relay_operator.py show-next  # print the generated next-action prompt
```

Runtime outputs land in the gitignored `ai_relay/tasks/`. For the full operator
runbook (every command, the push gate, and recovery steps) see
[`ai_relay/README.md`](ai_relay/README.md); for a high-level map see
[`docs/ai_relay_overview.md`](docs/ai_relay_overview.md).
