# Self-Improvement System — Integration Guide

This package adds a **rule-based**, **interpretable**, **offline** feedback
loop to the existing 1h Alpaca bot. Live trading logic is never auto-modified.
The optimizer can only *suggest* a new config; promotion to live is manual.

## Layout

```
stock-bot/
├── stock_bot_1h.py              # existing live bot — unchanged
├── strategy_config.json         # NEW: single source of truth for all params
├── execution_journal_*.csv      # already written by the bot
├── closed_trades.csv            # NEW: paired entry→exit, you append to this
├── optimization_runs/           # NEW: outputs land here, never overwrite live
│   └── <timestamp>/
│       ├── optimization_report.json
│       └── suggested_config.json   # only written if guardrails pass
└── analysis/
    ├── __init__.py
    ├── trade_loader.py
    ├── analyzer.py              # expectancy / win rate / breakdowns
    ├── optimizer.py             # walk-forward param sweep
    ├── suggestion_engine.py     # human-readable rules
    ├── guardrails.py            # accept/reject candidate configs
    └── __main__.py              # `python -m analysis ...`
```

## Hard rules

1. **The analysis package never imports `stock_bot_1h.py`** and never makes
   Alpaca trading calls. It is read-only against journals/CSVs.
2. **`strategy_config.json` is never overwritten** by the optimizer. Only
   `suggested_config.json` is produced. Promotion is `cp` by you, after review.
3. **No suggestion is auto-applied**, ever. Every recommendation is a sentence
   plus the evidence that produced it.
4. The guardrails in `analysis/guardrails.py` must pass — including
   out-of-sample expectancy improvement and no MDD increase — before a
   `suggested_config.json` is written at all.

## Step-by-step integration with the existing bot

### Step 1 — make the bot read from `strategy_config.json`

In `stock_bot_1h.py`, near the top (right after imports), add:

```python
import json as _json

def _load_strategy_config(path="strategy_config.json"):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return _json.load(f)
    except FileNotFoundError:
        return {}

_CFG = _load_strategy_config()

def _cfg(section, key, default):
    return _CFG.get(section, {}).get(key, default)
```

Then replace each hardcoded constant with a `_cfg(...)` lookup. Example:

```python
# was: RISK_PER_TRADE = 0.005
RISK_PER_TRADE = _cfg("risk", "risk_per_trade", 0.005)

# was: B_TIER_SIZE_MULT = 0.5
B_TIER_SIZE_MULT = _cfg("execution", "b_tier_size_mult", 0.5)

# was: RSI_BUY_LOW, RSI_BUY_HIGH = 30.0, 75.0
RSI_BUY_LOW  = _cfg("filters", "rsi_buy_low",  30.0)
RSI_BUY_HIGH = _cfg("filters", "rsi_buy_high", 75.0)
```

The defaults preserve current behavior, so the bot still runs if the JSON is
missing or malformed.

### Step 2 — append closed trades to `closed_trades.csv`

The execution journal records *submissions*, not *outcomes*. Add a small
writer that runs whenever a bracket position closes (Alpaca's reconciliation
helper already returns `entry_fill`, `exit_fill`, `exit_reason`,
`realized_pnl`):

```python
CLOSED_TRADES_FILE = "closed_trades.csv"

def append_closed_trade(*, opened_at, closed_at, symbol, direction,
                        setup_rank, qty, entry_price, exit_price,
                        sl_price, tp_price, exit_reason, realized_pnl,
                        atr_at_signal=None, hour_of_day=None,
                        client_order_id=""):
    import csv, os
    fields = [
        "opened_at", "closed_at", "symbol", "direction", "setup_rank",
        "qty", "entry_price", "exit_price", "sl_price", "tp_price",
        "exit_reason", "realized_pnl", "atr_at_signal", "hour_of_day",
        "client_order_id",
    ]
    new_file = not os.path.exists(CLOSED_TRADES_FILE)
    with open(CLOSED_TRADES_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new_file:
            w.writeheader()
        w.writerow({k: v if v is not None else "" for k, v in {
            "opened_at": opened_at, "closed_at": closed_at,
            "symbol": symbol, "direction": direction, "setup_rank": setup_rank,
            "qty": qty, "entry_price": entry_price, "exit_price": exit_price,
            "sl_price": sl_price, "tp_price": tp_price,
            "exit_reason": exit_reason, "realized_pnl": realized_pnl,
            "atr_at_signal": atr_at_signal, "hour_of_day": hour_of_day,
            "client_order_id": client_order_id,
        }.items()})
```

Call it from your existing reconciliation path where `_realized_pnl` and
`_classify_exit` already produce the right values.

### Step 3 — run the analyzer on a schedule

```
python -m analysis analyze \
  --journal execution_journal_stock_1h_v1.csv \
  --closed  closed_trades.csv \
  --out     reports/latest.json

python -m analysis suggest --report reports/latest.json
```

The `suggest` command prints lines like:

```
[ALERT] (overall_unhealthy) Profit factor 0.78 below 0.95 after 73 trades. ...
[WARN ] (b_tier_underperform) B-tier setups have negative expectancy ...
[INFO ] (overall_healthy) Overall expectancy +0.14R, profit factor 1.42, n=88 ...
```

### Step 4 — running the optimizer (offline only)

The optimizer needs a callable you provide that knows how to run **your**
backtest with a given config and time window:

```python
# my_backtest.py
from analysis.trade_loader import Trade

def run(config: dict, start_iso: str, end_iso: str) -> list[Trade]:
    """Run a backtest with `config` over [start_iso, end_iso) and return Trades.
    This is the only place strategy code is shared between live and optimize.
    """
    ...
```

Then:

```
python -m analysis optimize \
  --config         strategy_config.json \
  --grid           grids/rsi_atr.json \
  --backtest       my_backtest:run \
  --history-start  2024-01-01T00:00:00Z \
  --history-end    2026-04-01T00:00:00Z \
  --train-days     180 \
  --test-days      45 \
  --step-days      45 \
  --out-dir        optimization_runs/2026-04-27
```

A grid file is just JSON of dotted-path → list:

```json
{
  "filters.rsi_buy_high":   [70, 72, 75, 78],
  "filters.rsi_sell_low":   [22, 25, 28],
  "atr.sl_atr_mult":        [1.0, 1.25, 1.5, 1.75],
  "execution.b_tier_size_mult": [0.0, 0.25, 0.5]
}
```

### Step 5 — promotion to live

The optimizer only writes `suggested_config.json` when **all** guardrails
pass:

- G1: ≥ 50 total trades across train+test
- G2: test expectancy strictly > baseline test expectancy
- G3: test max drawdown ≤ baseline (no MDD tolerance by default)
- G4: train and test expectancy agree in sign
- G5: test profit factor ≥ 1.05

Even then, **promotion is manual**:

```bash
diff strategy_config.json optimization_runs/<ts>/suggested_config.json
# read the diff
# read the test_metrics in suggested_config.json _meta
# bump strategy_version if you accept (e.g. stock_1h_v2)
cp optimization_runs/<ts>/suggested_config.json strategy_config.json
```

When you bump `strategy_version`, the bot starts a fresh
`execution_journal_<version>.csv`, which preserves attribution between
old and new rules.

## Daily run via `nightly.bat`

The nightly job is two scripts in sequence:

1. `export_closed_trades.py` — pulls fresh closed bracket trades from Alpaca,
   pairs each parent with its filled TP/SL leg, and **appends only new rows**
   to `closed_trades.csv`. Dedup is by `client_order_id` (falling back to
   Alpaca's order id) so re-runs with overlapping windows are safe.
2. `run_analysis.py` — auto-discovers the newest `execution_journal_*.csv`,
   reads `closed_trades.csv`, writes a timestamped JSON into `reports/`, and
   prints overall metrics, breakdowns (symbol / setup rank / direction / hour
   / atr regime / exit reason), rejection counts, and human-readable
   suggestions.

`nightly.bat` chains them and writes a unified log to `reports\daily.log`.
Both scripts are **read-only** against Alpaca (no orders, no config writes).

```bash
# manual run (useful before scheduling)
nightly.bat

# look at the most recent run
type reports\daily.log
```

Manual one-off invocations of either script still work:

```bash
python export_closed_trades.py --days 90        # backfill
python run_analysis.py                          # report only
```

### Schedule once per day on Windows

Pick a time after US market close so the journal is fully written. 22:00
local is a reasonable default. The scheduled task should call
`nightly.bat` — not Python directly — so the export → analyze sequence
runs as one unit.

**Option A — `schtasks` (cmd.exe, run as your normal user):**

```bat
schtasks /Create /SC DAILY /ST 22:00 /TN "stock-bot-nightly" ^
  /TR "\"C:\Users\eskiD\OneDrive\Masaüstü\stock-bot\nightly.bat\"" ^
  /F
```

- `/F` overwrites an existing task with the same name.
- The outer quotes in `/TR` handle the spaces in the project path.
- stdout/stderr are appended to `reports\daily.log` by `nightly.bat`, so
  you don't need shell redirection in the `/TR` string.

To remove or run on demand:

```bat
schtasks /Delete /TN "stock-bot-nightly" /F
schtasks /Run /TN "stock-bot-nightly"
```

**Option B — PowerShell `Register-ScheduledTask` (more configurable):**

```powershell
$bat = "C:\Users\eskiD\OneDrive\Masaüstü\stock-bot\nightly.bat"
$action = New-ScheduledTaskAction `
    -Execute "cmd.exe" `
    -Argument "/c `"$bat`"" `
    -WorkingDirectory "C:\Users\eskiD\OneDrive\Masaüstü\stock-bot"
$trigger = New-ScheduledTaskTrigger -Daily -At 10:00pm
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable
Register-ScheduledTask -TaskName "stock-bot-nightly" `
    -Action $action -Trigger $trigger -Settings $settings -Force
```

`-StartWhenAvailable` lets a missed window (laptop asleep) catch up at
next wake. `-RunOnlyIfNetworkAvailable` skips runs when Alpaca is
unreachable instead of dirtying the log with auth errors.

### Pre-flight check before scheduling

Run `nightly.bat` manually once, then read the log:

```bash
nightly.bat
type reports\daily.log
```

You should see two `step` lines and `exit_code=0` for both. If the export
exits non-zero (e.g. credential error), `run_analysis.py` still runs against
whatever data is already on disk — that's intentional so a transient Alpaca
failure doesn't blank your nightly report.

If the bot uses a virtualenv, set `PYTHON` so `nightly.bat` uses the right
interpreter — either edit the line `if "%PYTHON%"=="" set "PYTHON=python"`
or set the env var system-wide:

```bat
setx PYTHON "C:\path\to\venv\Scripts\python.exe"
```

Task Scheduler does not source your shell profile, so `python` on the path
at the time of the scheduled run may differ from your interactive shell.

## What this system explicitly will NOT do

- Modify `strategy_config.json` automatically.
- Place, cancel, or replace orders.
- Apply machine learning, RL, or any opaque scoring.
- Add suggestion rules at runtime (rules must be code-reviewed).
- Recommend changes when sample size is below `MIN_BUCKET_TRADES`.

## Failure modes to be aware of

- **Insufficient samples.** Bucket reports below 10 trades are suppressed.
  This is the right behavior; do not lower it to "see something." Wait.
- **Look-ahead bias in `my_backtest.run`.** The optimizer cannot detect this.
  Make the backtest function deterministic and bar-aligned to live execution.
- **Drift between live execution and backtest fills.** If your live fill model
  and the backtester disagree, the test metrics overestimate edge. Validate
  by running the backtester over the live period and comparing to
  `closed_trades.csv`.
- **Overfitting via grid size.** A 6-dimensional grid with 5 values per axis
  is 15,625 candidates over the same out-of-sample window. Constrain grids
  to ≤ 3 dimensions per sweep. The guardrails help but do not fully prevent
  multiple-comparison effects.
