# Bot Work Queue (Safe Mode)

**Generated:** 2026-06-13
**Companion:** [`BOT_BUILD_START_REPORT.md`](BOT_BUILD_START_REPORT.md)
**Relay verdict at intake: GREEN → PROCEED.**

Work is triaged by risk. **GREEN** = safe, no behavior change, no approval
needed. **YELLOW** = requires explicit user approval before starting (touches a
sensitive seam or changes behavior). **RED** = forbidden in this phase. This
queue is documentation only; it commits to no edits beyond reports.

---

## GREEN — next smallest safe tasks (no approval needed)

Each is small, isolated, behavior-neutral, and verifier-backed. Ordered roughly
by value/effort.

1. **Run the full verifier suite + `run_analysis.py` and capture a baseline.**
   Pure observation; records the current LIVE BLOCKED snapshot. (Done as part of
   this report's check phase.)
2. **Confirm `PROJECT_STATUS.md` matches reality.** `verify_docs_status.py`
   checks the machine-readable facts (line count, verify count, gate values); if
   it flags drift, update only the descriptive prose. Docs-only.
3. **Documentation polish** — keep `README.md`, `PROJECT_STATUS.md`,
   `SAFETY_RECOVERY_AUDIT.md`, and these two queue/report files internally
   consistent. No code, no config.
4. **Add/extend a read-only verifier or test** that asserts an *existing*
   invariant (e.g. tighter assertions in a `verify_*.py`) without changing
   production code paths. Must stay stdlib-only and credential-free.
5. **Inventory / triage** — enumerate TODOs, dead code candidates, and
   doc gaps into a tracked list (report output only; no removals yet).
6. **Analysis-only reporting** — run `python run_analysis.py --rank A` to track
   the A-tier validation phase and summarize results in a doc. Read-only.

---

## YELLOW — requires explicit user approval before starting

These touch behavior or a sensitive seam. Do **not** begin without the user
saying go, even though the relay verdict is GREEN.

1. **Any change to `strategy/` (indicators, signals, ranking).** Alters what the
   bot trades. Needs approval + a verifier plan.
2. **Refactors inside `orchestration/`, `state/`, or `data/`** that change
   observable behavior or on-disk artifact format (journal/state/latest_signal).
   Schema changes must respect the journal-schema-ownership rule.
3. **MAE/MFE, analytics, or readiness *report* changes** (`analysis/`) that alter
   computed metrics or report semantics (presentation-only tweaks may be GREEN;
   metric changes are YELLOW).
4. **Adding a new symbol to `watch_symbols`** or any non-risk universe change in
   `strategy_config.json` — config edits are gated; needs approval.
5. **Dependency bumps** (`requirements.txt`) — can shift numeric/runtime behavior.
6. **Promoting B-tier or A-tier gate adjustments** based on validation results —
   strategy/risk-policy decision; user-owned.

---

## RED — forbidden in this phase (do not do, no exceptions)

1. **Enable live trading** — setting `go_live=true` or any real-order mode
   (`micro_live`/`live`).
2. **Modify `strategy_config.json`** — risk, sizing, gates, thresholds, or
   trading universe.
3. **Modify risk / sizing / broker / order submit-cancel-replace / live /
   account / readiness *behavior*** — `risk/`, `execution/`, and the live-gate
   decision logic in `live_gates.py`.
4. **Touch API keys or secrets** — `ALPACA_API_KEY`/`ALPACA_API_SECRET`, any
   credential or env wiring.
5. **Rewrite/backfill historical data** — `closed_trades.csv`, `trades_*_v1.csv`,
   execution journals.
6. **Extend the execution-journal schema outside `stock_bot_1h.py`.**
7. **Work on `ai_relay/`** — explicitly out of scope (this is not an AI-relay
   task).
8. **`git push`** — local commits only, and only when all checks pass.

---

## Recommended order of work

1. **Baseline & verify (GREEN #1).** Run all stock-bot `verify_*.py` +
   `python run_analysis.py`; confirm LIVE BLOCKED and a clean verifier sweep.
2. **Doc consistency (GREEN #2–3).** Resolve any `verify_docs_status.py` drift;
   keep reports/README/status aligned.
3. **Triage & read-only hardening (GREEN #4–5).** Capture TODO/test-gap
   inventory; add assertions for existing invariants only.
4. **A-tier validation tracking (GREEN #6).** Summarize `--rank A` results as
   the validation window progresses.
5. **Pause for approval before any YELLOW item.** Bring a concrete proposal +
   verifier plan to the user; do not start until approved.
6. **Never touch RED.**

Exit criterion for safe mode: documentation/baseline complete, full verifier
suite green, `run_analysis.py` still prints **LIVE BLOCKED**, working tree clean
except the two report files, and a local commit recorded (not pushed).
