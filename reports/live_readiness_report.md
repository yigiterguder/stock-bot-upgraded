# Live-readiness report

**Overall verdict: LIVE BLOCKED**

- scope: `canonical`   trades: 9   r_eligible: 9
- expectancy_r: **-0.7356**   profit_factor(R): **0.2542**   win_rate: **11.1%**
- max_drawdown_pct: **9.94**   max_consecutive_losses: **8**
- readiness generated_at_utc: `2026-06-06T04:44:29+00:00`

## Failed gates

- trades=9 < required 100
- expectancy_r=-0.735603 < required 0.1
- max_drawdown_pct=9.936912 > allowed 8.0
- overall.profit_factor: current=0.254163 required=>= 1.25 (None=no losses yet) -> raise profit factor over a real sample before going live
- overall.max_consecutive_losses: current=8 required=<= 5 -> loss streak exceeds limit; investigate strategy/regime
- overall.symbol_ready[AAPL]: current=fail:symbol[AAPL].data required=all per-symbol gates pass -> see per-symbol readiness; keep failing symbols watch-only
- overall.symbol_ready[AMZN]: current=fail:symbol[AMZN].trades,symbol[AMZN].expectancy_r,symbol[AMZN].profit_factor required=all per-symbol gates pass -> see per-symbol readiness; keep failing symbols watch-only
- overall.symbol_ready[META]: current=fail:symbol[META].data required=all per-symbol gates pass -> see per-symbol readiness; keep failing symbols watch-only
- overall.symbol_ready[MSFT]: current=fail:symbol[MSFT].data required=all per-symbol gates pass -> see per-symbol readiness; keep failing symbols watch-only
- overall.symbol_ready[NVDA]: current=fail:symbol[NVDA].data required=all per-symbol gates pass -> see per-symbol readiness; keep failing symbols watch-only
- overall.symbol_ready[TSLA]: current=fail:symbol[TSLA].data required=all per-symbol gates pass -> see per-symbol readiness; keep failing symbols watch-only
- overall.rank_ready[A]: current=fail:rank[A].trades,rank[A].expectancy_r,rank[A].profit_factor required=all A-tier gates pass -> A-tier not live-ready; keep paper-trading A-tier

## Per-symbol readiness

| symbol | allowlist | trades | expectancy_r | profit_factor | win_rate | max_dd% | max_consec_loss | gate |
|---|---|---|---|---|---|---|---|---|
| AMZN | trade | 4 | -0.1002 | 0.8491 | 25.0% | 2.17 | 3 | FAIL |
| GOOGL | watch | 5 | -1.2439 | 0.0000 | 0.0% | 8.68 | 5 | FAIL |

## Per-setup-rank readiness

| rank | enabled | trades | expectancy_r | profit_factor | win_rate | gate |
|---|---|---|---|---|---|---|
| A | yes | 3 | -0.3208 | 0.7010 | 33.3% | FAIL |
| B | no | 6 | -0.9430 | 0.0000 | 0.0% | FAIL |

## B-tier (observation-only)

- execution enabled: **no** (signals are logged, not traded)
- observed: trades=6 expectancy_r=-0.9430 profit_factor=0.0000 win_rate=0.0%

## Status consistency

- latest_signal JSON and signals_*.csv share one finalizer; a QUEUED/SUBMITTED status is never written without a real backing pending order.
- current latest_signal execution_status distribution: NO_SETUP=5, PENDING_NEXT_OPEN=2

## MAE / MFE excursion analysis

- computed: **11**   unavailable (no candle data): **3**
- avg MAE: **1.1725R**   avg MFE: **0.9004R**
- reached +0.5R: 45.5%   +1R: 36.4%   +1.5R: 18.2%   +2R: 18.2%
- avg time to MFE: 19.59h   avg time in trade: 49.89h

Diagnosis tag counts:
  - `stopped_with_no_room`: 6
  - `gave_back_winner`: 1


_report generated at 2026-06-06T04:44:30+00:00_
