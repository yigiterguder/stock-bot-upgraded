# Bot Build / Setup — Start Report (Safe Mode)

**Generated:** 2026-06-13
**Mode of this report:** documentation only — describes the repo, changes no
behavior. **Relay verdict at intake: GREEN → PROCEED.**

This report is the orienting snapshot for the stock-bot build/setup phase. It
records what exists, what the current live-readiness posture is, what is
blocking go-live, and what must not be touched while in safe mode. Companion
work plan: [`BOT_WORK_QUEUE.md`](BOT_WORK_QUEUE.md).

---

## 1. Current repo structure (summary)

The former monolith has been decomposed into focused, import-safe packages.
Every package is import-safe (no Alpaca client constructed, no credentials
required, no order submitted at import time).

| Path | Responsibility |
|------|----------------|
| `stock_bot_1h.py` | 1h run loop + entrypoints; re-exports the extracted layers (~4221 lines) |
| `stock_bot_daily.py` | daily-timeframe variant + backtest entrypoints |
| `bot_config.py` | config single-source-of-truth (the `strategy_config.json` seam, `_cfg`) |
| `live_gates.py` | pure, broker-free trading-mode + readiness + symbol-universe gates |
| `signal_status.py` | pure final-decision classifier for `latest_signal` |
| `data/` | market-data providers, on-disk cache, dataframe validation |
| `strategy/` | indicators, signal generation, setup ranking |
| `risk/` | position sizing, exposure / account-state caps |
| `execution/` | Alpaca order submission (market / bracket / stop) + protection / reconciliation (lazy SDK) |
| `orchestration/` | run-loop helpers (entry flow, safety flow, per-symbol flow) |
| `state/` | on-disk artifact writers (journal, latest_signal, paper_state) |
| `analysis/` | offline analytics, MAE/MFE, live-readiness report (`run_analysis.py`) |
| `ai_relay/` | AI relay / review tooling — **out of scope for this build phase** |
| `strategy_config.json` | tunable parameters + trading universe (trade/watch/disabled symbols) |
| `closed_trades.csv`, `trades_*_v1.csv` | historical trade artifacts (preserve; do not rewrite) |

Supporting docs: `PROJECT_STATUS.md` (machine-checked status snapshot),
`README.md`, `README_self_improve.md`, `SAFETY_RECOVERY_AUDIT.md`.

---

## 2. Main bot entry points

- **`python stock_bot_1h.py`** — default run = live/paper trading loop
  (`main()`, `stock_bot_1h.py:2756`). Flags: `backtest`/`--backtest`/`-b`
  → `main_backtest()`; `compare`/`--compare` → `run_comparison_backtest()`;
  `best`/`--best` → best-symbols table. Dispatch at `stock_bot_1h.py:3915`.
- **`python stock_bot_daily.py`** — daily variant (`main()`
  at `stock_bot_daily.py:1466`, `main_backtest()` at `:1695`,
  `__main__` at `:1757`).
- **`python run_analysis.py`** — offline analysis + readiness report;
  regenerates `reports/` and prints the `LIVE READY` / `LIVE BLOCKED` verdict.
  Exit 0 on success, 2 if there is nothing to analyze.
- **Batch wrappers:** `run_stock_bot.bat`, `nightly.bat`.

---

## 3. Config files

- **`strategy_config.json`** — single source of truth for all tunable strategy
  parameters and the trading universe. `config_version=2`,
  `strategy_version=stock_1h_v1`. Read at startup via `_cfg()` in
  `bot_config.py`. **The optimizer writes `suggested_config.json`, NEVER this
  file.** Key live-relevant values:
  - `mode = "paper"`
  - `live_gates.go_live = false`
  - `risk.risk_per_trade = 0.005` (0.5% equity/trade)
  - `atr.tp_atr_mult = 2.0`, `atr.sl_atr_mult = 1.5`
  - `execution.b_tier_trade_enabled = false` (B-tier signal-tracked only)
  - `symbols.trade_symbols = [AAPL, MSFT, AMZN, META, NVDA, TSLA]`;
    `watch_symbols = [GOOGL]` (watch-only pending recovery); `disabled = []`
  - `readiness.canonical_since = 2026-04-28` (excludes legacy pre-journaling trades)
- **`bot_config.py`** — config loader/seam; fails closed to built-in defaults on
  any malformed/missing config; imports only `json` + pure `live_gates`.
- **`requirements.txt`** — dependency manifest.

---

## 4. Safety gates

Live trading is **fail-closed**. Enforced by `live_gates.py` against
`strategy_config.json`. Going live requires ALL of:

1. 100+ closed paper trades (`min_trades_before_live=100`).
2. Positive expectancy R (`min_expectancy_r_before_live=0.10`).
3. Profit factor ≥ 1.25 (`min_profit_factor_before_live=1.25`).
4. Acceptable drawdown (`max_backtest_dd_before_live=8.0%`).
5. Clean broker/local account state (`require_no_dirty_account_state`).
6. No unprotected positions (`require_no_unprotected_positions`).
7. No broker/local mismatch (untracked broker positions are protected-only,
   never traded, and block new entries).
8. Fresh readiness report (`require_fresh_readiness_report`).
9. All `verify_*.py` passing.

Trading modes (safest → most permissive): `paper`, `shadow_live`, `micro_live`,
`live`. Only `micro_live`/`live` can ever reach the broker; `paper`/`shadow_live`
are signal-only by construction. An unknown/typo mode degrades to `paper`.
Per-symbol gates (`min_trades=30`, `min_expectancy_r=0.0`, `min_pf=1.0`, …) and
per-rank gates (A enabled @ min_trades=50; **B hard-disabled**) apply on top of
the allowlist. Even with all gates green, real orders additionally require the
operator to explicitly set `go_live=true` and a real-order mode.

---

## 5. Verifier files

**46 `verify_*.py` scripts** in repo root (stdlib-only, credential-free, each
exits 0 when all checks pass). Split:

- **Stock-bot verifiers (32)** — in scope:
  `verify_closed_trades_schema`, `verify_config_seam`, `verify_config_ssot`,
  `verify_data_extraction`, `verify_docs_status`, `verify_full_system_dry_run`,
  `verify_import_safety_no_alpaca`, `verify_indicators`,
  `verify_journal_append_schema`, `verify_journal_extraction`,
  `verify_latest_signal_extraction`, `verify_live_gates`, `verify_mae_mfe`,
  `verify_orchestration_extraction`, `verify_orders_extraction`,
  `verify_paper_state_extraction`, `verify_position_divergence`,
  `verify_project_stage`, `verify_protection_extraction`, `verify_r_coverage`,
  `verify_reconciliation`, `verify_report_signal_consistency`,
  `verify_risk_extraction`, `verify_safety_recovery_audit`,
  `verify_signal_extraction`, `verify_stage4a_metadata`, `verify_stage_report`,
  `verify_stage_signal_status`, `verify_stage_status_consistency`,
  `verify_state_hygiene`, `verify_testability`, `verify_trading_universe`.
- **AI relay verifiers (14)** — **out of scope** for this phase:
  `verify_ai_api_bridge`, `verify_ai_relay_*` (autonomous_runner,
  claude_next_prompt, consumer, docs, escalation_policy, guard, loop,
  openai_review, operator, packet, pipeline, release_report, verifier_summary).

Recommended smoke set (from README): `verify_config_ssot`, `verify_live_gates`,
`verify_project_stage`, `verify_stage_status_consistency`.

---

## 6. Current trading / live-readiness status

- **Live verdict: LIVE BLOCKED** — paper-only; real-money orders refused.
- `GO_LIVE = false`, `mode = paper`.
- B-tier disabled (signal-tracked only, can never become executable).
- A-tier in a validation phase (evaluate A alone over a window of closes; no
  rule/risk changes) — tracker: `python run_analysis.py --rank A`.
- Closed-trade volume is well below the 100-trade gate (canonical window opens
  `2026-04-28`; legacy pre-journaling trades excluded from readiness metrics).
- No open positions/orders in current paper state
  (`paper_trade_state_stock_1h.json` → `pending_orders = {}`).
- Safety-recovery history audited (`SAFETY_RECOVERY_AUDIT.md`): all 12 historical
  safety events trace to legacy non-idempotent journaling or broker
  eventual-consistency at bracket attach — **no genuine surviving unprotected
  position or broker/local mismatch**. Enforced by
  `verify_safety_recovery_audit.py`.

---

## 7. Known blockers (to go-live)

1. **Trade count** — far below `min_trades_before_live=100`.
2. **Expectancy / profit factor** — not yet clearing the positive-expectancy
   and PF ≥ 1.25 bars in the canonical window.
3. **Drawdown** — must stay within the 8.0% backtest-DD bar.
4. **GOOGL** — watch-only pending recovery (expectancy ≈ −1.24R, 0% win rate);
   excluded from trade universe.
5. **Operator switch** — `go_live=false` by design; not to be flipped in this
   phase.

These are gating *facts*, not tasks to "fix" in safe mode — they resolve only by
accumulating honest paper results, not by editing config.

---

## 8. What must NOT be touched yet (safe-mode constraints)

- **Do not enable live trading** (no `go_live=true`, no real-order mode).
- **Do not modify `strategy_config.json`** (params, gates, universe, risk).
- **Do not modify risk, sizing, broker, order submit/cancel/replace, live,
  account, or readiness behavior** — i.e. `risk/`, `execution/`, the live-gate
  decision logic in `live_gates.py`, and readiness evaluation stay frozen.
- **Do not touch API keys or secrets** (`ALPACA_API_KEY` / `ALPACA_API_SECRET`,
  any credential or env wiring).
- **Do not rewrite or backfill historical data** (`closed_trades.csv`,
  `trades_*_v1.csv`, execution journals) — preserve legacy rows as-is.
- **Do not extend the execution journal schema** outside `stock_bot_1h.py`
  (schema ownership rule).
- **AI relay (`ai_relay/`) is out of scope** for this build phase.
- **Do not push.** Local commits only, and only when all checks pass.

Allowed in safe mode: **documentation/report files only** (this report,
`BOT_WORK_QUEUE.md`).
