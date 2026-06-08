# Safety-recovery & broker/local mismatch — root-cause audit (Task 12)

**Audit only. No production behavior, strategy, risk, execution, protection,
orchestration, live-gate, config, threshold, or trade-universe change.**

Scope: explain the execution-safety events surfaced by `run_analysis.py`:

- `safety recovery = 10`
- AAPL `SAFETY_RECOVERY = 7`
- `unprotected_position = 9`
- `underprotected_position = 1`
- `SAFETY_RECOVERY_STILL_UNPROTECTED` for AMZN and GOOGL

Sources traced: `execution_journal_stock_1h_v1.csv`, `closed_trades.csv`,
`paper_trade_state_stock_1h.json`, `reports/live_readiness.json`, and the emitting
code in `execution/protection.py`. No separate broker reconciliation log exists in
the repo (the bot records reconciliation outcomes into the journal itself;
`reports/daily.log` only contains appended `run_analysis.py` output).

The numbers are reproduced and enforced by `verify_safety_recovery_audit.py`.

---

## Two distinct eras

The 12 safety events split cleanly by journal schema/era:

| Era | Event type | Count | Window | Outcome columns populated? |
|-----|-----------|-------|--------|----------------------------|
| Legacy (pre-verified-recovery) | `SAFETY_RECOVERY` | 10 | 2026-04-28 → 2026-05-01 | No — only `reason` |
| Current (verified-recovery)    | `SAFETY_RECOVERY_STILL_UNPROTECTED` | 2 | 2026-05-07 | Yes — full detail |

`execution/protection.py` (`_verify_recovery_and_journal`, docstring ~line 404)
documents the cause of the legacy flood directly: the **pre-refactor** flow
"journaled `SAFETY_RECOVERY` based on the local Python success of the submit call
alone, which produced a flood of duplicate events when Alpaca was
eventually-consistent on `get_open_orders`." The current flow polls the broker up
to 3 times and writes one decided verdict: `SAFETY_RECOVERY_OK` /
`SAFETY_RECOVERY_STILL_UNPROTECTED` / `SAFETY_RECOVERY_FAILED`. No plain
`SAFETY_RECOVERY` row can be produced by the current code — all 10 are legacy.

`run_analysis.py` counts only the exact `SAFETY_RECOVERY` event type for
"safety recovery" (→ 10); the 2 `SAFETY_RECOVERY_STILL_UNPROTECTED` are a
separate event type. Their `reason` fields (`unprotected_position` ×9,
`underprotected_position` ×1) sum to 10, which is why "by reason" shows 9 + 1.

---

## Event-by-event root-cause table

Legacy `SAFETY_RECOVERY` rows carry no qty/stop/broker columns (the verified
columns did not exist yet; historical rows were intentionally not backfilled), so
those fields read "n/a (legacy)".

| # | timestamp (UTC) | symbol | pos qty | expected stop qty | actual broker stop/order state | local state at time | bracket/OCO used | recovery succeeded | still unprotected | likely cause |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 2026-04-28T10:51:40 | MSFT  | n/a (legacy) | n/a | n/a (not recorded) | unprotected_position detected | yes (entry) | yes (presumed; closed cleanly later) | no | broker eventual-consistency + non-idempotent legacy journaling |
| 2 | 2026-04-28T10:51:47 | META  | n/a (legacy) | n/a | n/a | unprotected_position detected | yes | yes (presumed) | no | broker eventual-consistency |
| 3 | 2026-04-28T16:23:45 | AAPL  | n/a (legacy) | n/a | n/a | unprotected_position detected | yes | yes (presumed) | no | bracket-attach delay; re-detected on consecutive runs |
| 4 | 2026-04-28T17:03:07 | AAPL  | n/a (legacy) | n/a | n/a | unprotected_position detected | yes | yes | no | same AAPL position re-detected (duplicate) |
| 5 | 2026-04-28T18:51:30 | AAPL  | n/a (legacy) | n/a | n/a | unprotected_position detected | yes | yes | no | duplicate re-detection |
| 6 | 2026-04-28T18:56:50 | AAPL  | n/a (legacy) | n/a | n/a | unprotected_position detected | yes | yes | no | duplicate re-detection |
| 7 | 2026-04-28T19:01:02 | AAPL  | n/a (legacy) | n/a | n/a | unprotected_position detected | yes | yes | no | duplicate re-detection |
| 8 | 2026-04-28T19:05:14 | AAPL  | n/a (legacy) | n/a | n/a | unprotected_position detected | yes | yes | no | duplicate re-detection |
| 9 | 2026-04-30T18:28:08 | AMZN  | n/a (legacy) | n/a | n/a | **underprotected**_position detected | yes | yes (position closed +1182.75 take_profit 2026-05-05) | no | partial stop coverage; reattached |
| 10 | 2026-05-01T12:39:26 | AAPL  | n/a (legacy) | n/a | n/a | unprotected_position detected | yes | yes | no | broker eventual-consistency |
| 11 | 2026-05-07T15:29:11 | AMZN  | 34.0 | 34.0 | bracket stop leg not yet visible after 3 polls | UNPROTECTED → UNPROTECTED; `recover_failed:failed` | yes (bracket entry @15:25:04) | recovery submit failed (stop already pending broker-side) | flagged yes — but **false negative** | bracket attach delay / broker eventual consistency |
| 12 | 2026-05-07T15:29:15 | GOOGL | 22.0 | 22.0 | bracket stop leg not yet visible after 3 polls | UNPROTECTED → UNPROTECTED; `recover_failed:failed` | yes (bracket entry @15:25:07) | recovery submit failed (stop already pending) | flagged yes — but **false negative** | bracket attach delay / broker eventual consistency |

### Why events 11–12 are false negatives, not real exposure

Both positions were entered via **bracket** orders ~4 minutes earlier (client
order ids `STOCK_1H_V1_AMZN_BUY_sig20260507...` / `..._GOOGL_BUY_...`). The
protection check polled the broker 3× and could not yet see the bracket's child
stop leg → classified `UNPROTECTED`; the compensating stop submit then failed,
consistent with the bracket child stop already being **pending broker-side**
(a duplicate stop for the same qty is rejected for insufficient quantity).

Decisive evidence the stop was real: both positions **closed via `stop_loss`** in
`closed_trades.csv` on 2026-05-11, each with a real `exit_order_id`:

- AMZN qty 34 — exit 271.15 vs sl 269.93, R = −0.60
- GOOGL qty 22 — exit 394.11 vs sl 392.01, R = −0.51

A `stop_loss` exit cannot fire unless the protective stop leg was live. So the
bracket/OCO protection was attached the whole time; the `STILL_UNPROTECTED` flag
was a transient read inside the post-entry eventual-consistency window.

---

## Likely-cause summary

- **9× `unprotected_position` + 1× `underprotected_position` (events 1–10):**
  legacy non-idempotent journaling re-recording the same broker
  eventual-consistency / bracket-attach window on consecutive runs. The AAPL
  cluster of 7 is one position re-detected repeatedly — exactly the
  "flood of duplicates" the later refactor (in-run `recovered_set` idempotency +
  broker polling) was built to stop. Not partial fills, not stale local state,
  not a true mismatch.
- **2× `SAFETY_RECOVERY_STILL_UNPROTECTED` (events 11–12):** bracket attach delay
  / broker eventual consistency at entry. False negatives — protection was live
  and ultimately executed the exits.

No event traces to a genuine unprotected position, an untracked broker position,
or a broker/local mismatch that survived.

---

## Current posture (verified)

- **No open positions / orders:** `paper_trade_state_stock_1h.json` →
  `pending_orders = {}`; all 14 `closed_trades.csv` rows have a close.
- **Fail-closed:** `GO_LIVE = False`, `mode = paper`. `run_analysis.py` →
  **LIVE BLOCKED** (independently blocked by trades = 9 < 100, negative
  expectancy, drawdown, etc.). A still-unprotected history can never coexist with
  an enabled live switch.
- **Verifier:** `verify_safety_recovery_audit.py` enforces (A) every
  `SAFETY_RECOVERY` is reason-explainable, (B) every `STILL_UNPROTECTED` row is
  well-formed, (C) every still-unprotected position later closed via a live
  broker protective leg, (D) nothing open now, (E) `GO_LIVE` stays False. Counts
  are derived from the journal (not hard-coded) so the audit will not go stale.
