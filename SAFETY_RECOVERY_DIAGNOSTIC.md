# Safety-recovery diagnostic  current-state snapshot

**Read-only diagnostic. No production behavior, strategy, risk, execution,
protection, orchestration, live-gate, config, threshold, or trade-universe
change.** This file only *observes*; it writes no runtime artifact.

**Generated:** 2026-06-13 (snapshot of the live artifacts as of that date)
**Companion (root cause):** [`SAFETY_RECOVERY_AUDIT.md`](SAFETY_RECOVERY_AUDIT.md)
**Enforcing verifier:** `verify_safety_recovery_audit.py` (stdlib-only, no creds)

This is a point-in-time *health snapshot* of the execution-safety surface. Where
`SAFETY_RECOVERY_AUDIT.md` explains **why** each historical safety event fired,
this report answers **"is the bot safe right now, and do the recorded numbers
still reconcile"** Every figure below is re-derivable from the named artifact 
no value is hand-entered.

---

## 1. Headline posture

| Question | Answer | Source |
|---|---|---|
| Live verdict | **LIVE BLOCKED** | `reports/live_readiness_report.md` |
| `GO_LIVE` | **False** | `bot_config.py`  `strategy_config.json` `live_gates.go_live=false` |
| Trading mode | **paper** | `strategy_config.json` `mode="paper"` |
| Open positions / pending orders | **none** | `paper_trade_state_stock_1h.json` `pending_orders={}` |
| Unresolved safety events | **0** | journal + `closed_trades.csv` cross-check (3) |
| Genuine unprotected exposure (ever) | **0** | 3 |

The bot is fail-closed. A still-unprotected history can never coexist with an
enabled live switch  and the live switch is off, plus independently blocked by
the readiness gates (4).

---

## 2. Safety-event tally (re-derived from the journal)

Counted directly from `execution_journal_stock_1h_v1.csv` by `event_type`:

| Event type | Count | Breakdown |
|---|---|---|
| `SAFETY_RECOVERY` (legacy) | **10** | reason `unprotected_position` 9, `underprotected_position` 1 |
| `SAFETY_RECOVERY_STILL_UNPROTECTED` (current era) | **2** | AMZN qty 34.0, GOOGL qty 22.0 |

By symbol for the 10 legacy rows: AAPL 7, MSFT 1, META 1, AMZN 1. The AAPL
cluster of 7 is one position re-detected across consecutive runs  the
"flood of duplicates" the verified-recovery refactor was built to stop. These
match the `safety recovery = 10` / `AAPL SAFETY_RECOVERY = 7` /
`unprotected=9` / `underprotected=1` figures `run_analysis.py` surfaces and the
counts in `SAFETY_RECOVERY_AUDIT.md` exactly.

No plain `SAFETY_RECOVERY` row is producible by the current code path; all 10 are
pre-refactor legacy (window 2026-04-28  2026-05-01). See the audit for the
era split and per-event root cause.

---

## 3. Resolution check for the 2 still-unprotected events

The only events from the **current** verified-recovery era are the two
`SAFETY_RECOVERY_STILL_UNPROTECTED` rows (both 2026-05-07, ~4 min after a
bracket entry). Both reconcile to a real broker-side protective exit in
`closed_trades.csv`:

| Symbol | Qty | Flagged (journal) | Closed via | exit_order_id | R |
|---|---|---|---|---|---|
| AMZN | 34.0 | 2026-05-07T15:29:11 | `stop_loss` 2026-05-11 | `417f577f-4a4d-4115-915a-560eb29f5306` | 0.5995 |
| GOOGL | 22.0 | 2026-05-07T15:29:15 | `stop_loss` 2026-05-11 | `a93f7836-cfdc-49af-8a34-2c7475e90ebf` | 0.5059 |

A `stop_loss` exit cannot fire unless the protective stop leg was live, so both
flags were transient reads inside the post-entry eventual-consistency window 
**false negatives, not real exposure.** 0 of 2 remain unresolved.

---

## 4. Why live stays blocked (independent of safety history)

Even with safety fully reconciled, the readiness gates block live on their own
(`reports/live_readiness.json`, scope `canonical`, generated 2026-06-13T16:33:38Z):

| Gate | Current | Required | Pass |
|---|---|---|---|
| Closed trades | 9 |  100 |  |
| Expectancy R | 0.7356 |  0.1 |  |
| Profit factor | 0.2542 |  1.25 |  |
| Max drawdown % | 9.94 |  8.0 |  |
| Max consecutive losses | 8 |  5 |  |
| `go_live` switch | false | true |  |

LIVE BLOCKED is over-determined: even a perfect safety record could not flip it.

---

## 5. Diagnostic checklist (mirrors the verifier's AE)

Status of each invariant `verify_safety_recovery_audit.py` enforces, against the
artifacts read for this snapshot:

| # | Invariant | Observed | Status |
|---|---|---|---|
| A | Every `SAFETY_RECOVERY` row has a recognized detection reason | 10/10 `unprotected`/`underprotected` |  |
| B | Every `STILL_UNPROTECTED` row well-formed (qty>0, before=UNPROTECTED, poll attempts recorded) | 2/2 (qty 34/22, 3 polls each) |  |
| C | Every still-unprotected (symbol, qty) later closed via a live protective leg | 2/2 via `stop_loss` w/ real exit_order_id |  |
| D | Nothing open now (no pending orders; every trade closed) | `pending_orders={}`; all 14 `closed_trades` rows closed |  |
| E | `GO_LIVE` is False (fail-closed) | `GO_LIVE=False` |  |

Counts are derived from the journal, not hard-coded, so this diagnostic does not
go stale as new events accrue  re-run the verifier to refresh the verdict.

---

## How to reproduce

```
python verify_safety_recovery_audit.py   # exit 0 = all of AE pass
python run_analysis.py                    # regenerates reports/, prints LIVE BLOCKED
```

All inputs are local artifacts (`execution_journal_stock_1h_v1.csv`,
`closed_trades.csv`, `paper_trade_state_stock_1h.json`, `bot_config.py`,
`reports/live_readiness*.{json,md}`). No network, no credentials.
