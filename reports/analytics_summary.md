# Analytics summary (Stage 3B diagnostics)

- generated_at_utc: 2026-06-06T03:45:53+00:00
- source_closed_csv: closed_trades.csv
- canonical_since: 2026-04-28T00:00:00+00:00
- canonical_since_reason: Exclude pre-journaling/manual legacy trades (e.g. the AAPL SELL opened 2026-04-22, manual_flatten, no recoverable SL) from the live-readiness window. These trades have no bot-managed stop and therefore no honest R; they are kept in closed_trades.csv but excluded from the canonical readiness metrics.
- start_equity (for max_drawdown_pct): 10000.0

> Diagnostics only. This does NOT indicate live readiness; the live gate remains authoritative and currently fail-closed.

## Setup metadata fields

- present: ['setup_rank']
- missing (not logged yet; do not invent): ['setup_type', 'signal_reason', 'trend_regime', 'price_vs_ema50', 'rsi_state', 'atr_regime', 'session_bucket', 'data_source', 'signal_bar_time', 'signal_bar_close_time', 'signal_type', 'volatility_regime']
- proposal: Fields listed under 'missing' are not logged yet (or carry no value in this window). signal_type / volatility_regime have no signal-time source in the current strategy; to add them, classify at signal time in compute_setup_metadata (stock_bot_1h.py) and carry them through the ORDER_SUBMITTED journal row + export_closed_trades.py, same as the Stage 4A fields. Do NOT backfill historical rows (preserve history); analytics will show them once new trades carry the fields.

## FULL HISTORY (all closed trades, legacy included)

### Full history

| overall | 14 | 13 | -0.4298 | -5.5874 | 0.3077 | 0.4318 | 9.7195 | 1.0617 | -1.0927 | 2.2561 | -2.0459 |

- long expectancy_r: -0.4298 (13 trades)
- short expectancy_r: 0.0000 (1 trades)
- shorts underperform longs: False

#### By symbol

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| AAPL | 2 | 1 | -0.9577 | -0.9577 | 0.0000 | 0.0000 | 1.3896 | 0.0000 | -0.9577 | -0.9577 | -0.9577 |
| AMZN | 4 | 4 | -0.1002 | -0.4009 | 0.2500 | 0.8491 | 2.1744 | 2.2561 | -0.8857 | 2.2561 | -1.0586 |
| GOOGL | 6 | 6 | -0.7398 | -4.4388 | 0.1667 | 0.2863 | 8.4349 | 1.7807 | -1.2439 | 1.7807 | -2.0459 |
| NVDA | 2 | 2 | 0.1050 | 0.2100 | 1.0000 | inf | 0.0000 | 0.1050 | 0.0000 | 0.1503 | 0.0597 |

#### By direction

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| BUY | 13 | 13 | -0.4298 | -5.5874 | 0.3077 | 0.4318 | 9.7111 | 1.0617 | -1.0927 | 2.2561 | -2.0459 |
| SELL | 1 | 0 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0994 | 0.0000 | 0.0000 | 0.0000 | 0.0000 |

#### By exit reason

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| manual_flatten | 1 | 0 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0994 | 0.0000 | 0.0000 | 0.0000 | 0.0000 |
| stop_loss | 9 | 9 | -1.0927 | -9.8342 | 0.0000 | 0.0000 | 12.4024 | 0.0000 | -1.0927 | -0.5059 | -2.0459 |
| take_profit | 4 | 4 | 1.0617 | 4.2467 | 1.0000 | inf | 0.0000 | 1.0617 | 0.0000 | 2.2561 | 0.0597 |

#### By hour (UTC entry)

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 13 | 3 | 3 | 0.6636 | 1.9907 | 1.0000 | inf | 0.0000 | 0.6636 | 0.0000 | 1.7807 | 0.0597 |
| 15 | 3 | 3 | -0.7593 | -2.2778 | 0.0000 | 0.0000 | 3.5508 | 0.0000 | -0.7593 | -0.5059 | -1.1724 |
| 16 | 3 | 2 | -1.2476 | -2.4952 | 0.0000 | 0.0000 | 1.6873 | 0.0000 | -1.2476 | -1.2379 | -1.2574 |
| 18 | 3 | 3 | -0.2828 | -0.8485 | 0.3333 | 0.7267 | 4.2463 | 2.2561 | -1.5523 | 2.2561 | -2.0459 |
| 19 | 2 | 2 | -0.9783 | -1.9566 | 0.0000 | 0.0000 | 2.5152 | 0.0000 | -0.9783 | -0.9577 | -0.9989 |

#### By session

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| close | 2 | 2 | -0.9783 | -1.9566 | 0.0000 | 0.0000 | 2.5152 | 0.0000 | -0.9783 | -0.9577 | -0.9989 |
| mid_session | 9 | 8 | -0.7027 | -5.6216 | 0.1250 | 0.2864 | 8.8493 | 2.2561 | -1.1254 | 2.2561 | -2.0459 |
| open | 3 | 3 | 0.6636 | 1.9907 | 1.0000 | inf | 0.0000 | 0.6636 | 0.0000 | 1.7807 | 0.0597 |

#### By setup rank

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A | 3 | 3 | -0.3208 | -0.9623 | 0.3333 | 0.7010 | 5.9196 | 2.2561 | -1.6092 | 2.2561 | -2.0459 |
| B | 6 | 6 | -0.9430 | -5.6581 | 0.0000 | 0.0000 | 4.4925 | 0.0000 | -0.9430 | -0.5059 | -1.2574 |
| untagged | 5 | 4 | 0.2582 | 1.0330 | 0.7500 | 2.0786 | 1.3896 | 0.6636 | -0.9577 | 1.7807 | -0.9577 |

#### Data quality

- trades_in_window_r_ineligible: 0
- trades_missing_direction: 0
- trades_missing_entry_or_exit_price: 0
- trades_missing_qty: 0
- trades_missing_sl: 1
- trades_missing_tp: 1
- trades_non_finite_r: 0
- trades_outside_canonical_window: 5

Setup-metadata coverage (blank does NOT fail readiness):
  - atr_regime: with_value=0 missing=14 in_csv_header=True
  - data_source: with_value=0 missing=14 in_csv_header=True
  - price_vs_ema50: with_value=0 missing=14 in_csv_header=True
  - rsi_state: with_value=0 missing=14 in_csv_header=True
  - session_bucket: with_value=0 missing=14 in_csv_header=True
  - setup_type: with_value=0 missing=14 in_csv_header=True
  - signal_bar_close_time: with_value=0 missing=14 in_csv_header=True
  - signal_bar_time: with_value=0 missing=14 in_csv_header=True
  - signal_reason: with_value=0 missing=14 in_csv_header=True
  - trend_regime: with_value=0 missing=14 in_csv_header=True

## CANONICAL WINDOW (>= canonical_since)

### Canonical window

| overall | 9 | 9 | -0.7356 | -6.6204 | 0.1111 | 0.2542 | 9.9369 | 2.2561 | -1.1096 | 2.2561 | -2.0459 |

- long expectancy_r: -0.7356 (9 trades)
- short expectancy_r: 0.0000 (0 trades)
- shorts underperform longs: False

#### By symbol

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| AMZN | 4 | 4 | -0.1002 | -0.4009 | 0.2500 | 0.8491 | 2.1744 | 2.2561 | -0.8857 | 2.2561 | -1.0586 |
| GOOGL | 5 | 5 | -1.2439 | -6.2195 | 0.0000 | 0.0000 | 8.6806 | 0.0000 | -1.2439 | -0.5059 | -2.0459 |

#### By direction

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| BUY | 9 | 9 | -0.7356 | -6.6204 | 0.1111 | 0.2542 | 9.9369 | 2.2561 | -1.1096 | 2.2561 | -2.0459 |

#### By exit reason

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| stop_loss | 8 | 8 | -1.1096 | -8.8765 | 0.0000 | 0.0000 | 11.1122 | 0.0000 | -1.1096 | -0.5059 | -2.0459 |
| take_profit | 1 | 1 | 2.2561 | 2.2561 | 1.0000 | inf | 0.0000 | 2.2561 | 0.0000 | 2.2561 | 2.2561 |

#### By hour (UTC entry)

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 15 | 3 | 3 | -0.7593 | -2.2778 | 0.0000 | 0.0000 | 3.5508 | 0.0000 | -0.7593 | -0.5059 | -1.1724 |
| 16 | 2 | 2 | -1.2476 | -2.4952 | 0.0000 | 0.0000 | 1.5879 | 0.0000 | -1.2476 | -1.2379 | -1.2574 |
| 18 | 3 | 3 | -0.2828 | -0.8485 | 0.3333 | 0.7267 | 4.2463 | 2.2561 | -1.5523 | 2.2561 | -2.0459 |
| 19 | 1 | 1 | -0.9989 | -0.9989 | 0.0000 | 0.0000 | 1.2250 | 0.0000 | -0.9989 | -0.9989 | -0.9989 |

#### By session

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| close | 1 | 1 | -0.9989 | -0.9989 | 0.0000 | 0.0000 | 1.2250 | 0.0000 | -0.9989 | -0.9989 | -0.9989 |
| mid_session | 8 | 8 | -0.7027 | -5.6216 | 0.1250 | 0.2864 | 8.8415 | 2.2561 | -1.1254 | 2.2561 | -2.0459 |

#### By setup rank

| bucket | trades | r_eligible_trades | expectancy_r | total_r | win_rate | profit_factor | max_drawdown_pct | avg_win_r | avg_loss_r | largest_win_r | largest_loss_r |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A | 3 | 3 | -0.3208 | -0.9623 | 0.3333 | 0.7010 | 5.9196 | 2.2561 | -1.6092 | 2.2561 | -2.0459 |
| B | 6 | 6 | -0.9430 | -5.6581 | 0.0000 | 0.0000 | 4.4925 | 0.0000 | -0.9430 | -0.5059 | -1.2574 |

#### Data quality

- trades_in_window_r_ineligible: 0
- trades_missing_direction: 0
- trades_missing_entry_or_exit_price: 0
- trades_missing_qty: 0
- trades_missing_sl: 0
- trades_missing_tp: 0
- trades_non_finite_r: 0
- trades_outside_canonical_window: 0

Setup-metadata coverage (blank does NOT fail readiness):
  - atr_regime: with_value=0 missing=9 in_csv_header=True
  - data_source: with_value=0 missing=9 in_csv_header=True
  - price_vs_ema50: with_value=0 missing=9 in_csv_header=True
  - rsi_state: with_value=0 missing=9 in_csv_header=True
  - session_bucket: with_value=0 missing=9 in_csv_header=True
  - setup_type: with_value=0 missing=9 in_csv_header=True
  - signal_bar_close_time: with_value=0 missing=9 in_csv_header=True
  - signal_bar_time: with_value=0 missing=9 in_csv_header=True
  - signal_reason: with_value=0 missing=9 in_csv_header=True
  - trend_regime: with_value=0 missing=9 in_csv_header=True

