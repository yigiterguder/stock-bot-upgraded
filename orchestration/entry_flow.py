"""ENTRY flow: queued paper order -> validated -> sized -> broker bracket (orchestration layer).

Extracted from stock_bot_1h.py (decomposition Task 9). Owns the single run-loop
entry orchestrator:

  fill_pending_paper_order  take a queued pending entry for a symbol and, only
                            if every gate passes, submit a broker-side OCO
                            bracket; then poll + verify protection.

It is pure coordination of the already-extracted layers — it introduces no new
strategy, risk, data, or execution behavior, and it does NOT contain any order
primitive (the bracket submit still routes through the unchanged
execution.orders.submit_alpaca_bracket_order, which enforces the live gate, so
GO_LIVE=False blocks every real order). Fail-closed gates are preserved exactly:
emergency stop, untrusted state, B-tier-disabled, pending age-out, live
readiness, market-closed, duplicate bar, drift, daily-DD kill switch, qty<1,
exposure cap, buying power, shortability, and missing TP/SL all abort the entry.

Behavior is preserved verbatim. Every broker / data / signal / risk / journal
dependency and every config constant remains owned by stock_bot_1h and is bound
from a thin lazy bot handle at the top of the function, so the body below is
identical to the original and any monkeypatching is honored. This module imports
no Alpaca SDK at module load and is credential-free on import.
"""
import datetime
import time


def _bot():
    """Lazy handle to stock_bot_1h for all broker/data/signal/risk/journal
    helpers and config constants. Lazy import avoids an orchestration<->bot
    cycle and keeps this module credential-free on import."""
    import stock_bot_1h as _b
    return _b


def fill_pending_paper_order(state, symbol, candle):
    _b = _bot()
    # ---- config / flags (owned by stock_bot_1h) ----
    EMERGENCY_STOP = _b.EMERGENCY_STOP
    B_TIER_TRADE_ENABLED = _b.B_TIER_TRADE_ENABLED
    B_TIER_SIZE_MULT = _b.B_TIER_SIZE_MULT
    MAX_PENDING_AGE_HOURS = _b.MAX_PENDING_AGE_HOURS
    MAX_ENTRY_DRIFT_PCT = _b.MAX_ENTRY_DRIFT_PCT
    MAX_ENTRY_DRIFT_ATR = _b.MAX_ENTRY_DRIFT_ATR
    RISK_PER_TRADE = _b.RISK_PER_TRADE
    GO_LIVE = _b.GO_LIVE
    LIVE_RISK_MULTIPLIER = _b.LIVE_RISK_MULTIPLIER
    TRADING_MODE = _b.TRADING_MODE
    _CFG = _b._CFG
    MAX_POSITION_PCT = _b.MAX_POSITION_PCT
    MIN_STOP_PCT = _b.MIN_STOP_PCT
    MAX_TOTAL_EXPOSURE_PCT = _b.MAX_TOTAL_EXPOSURE_PCT
    STRATEGY_VERSION = _b.STRATEGY_VERSION
    ATR_PERIOD = _b.ATR_PERIOD
    # ---- helpers (owned by stock_bot_1h or re-exported there) ----
    live_gates = _b.live_gates
    state_is_trusted = _b.state_is_trusted
    live_entries_allowed = _b.live_entries_allowed
    is_us_market_open_now = _b.is_us_market_open_now
    current_market_session = _b.current_market_session
    normalize_utc = _b.normalize_utc
    has_open_position = _b.has_open_position
    has_open_order = _b.has_open_order
    get_execution_buffer = _b.get_execution_buffer
    _compute_sl_tp = _b._compute_sl_tp
    get_alpaca_account_snapshot = _b.get_alpaca_account_snapshot
    fetch_candles = _b.fetch_candles
    data_is_entry_safe = _b.data_is_entry_safe
    calculate_ema_series = _b.calculate_ema_series
    calculate_rsi_series = _b.calculate_rsi_series
    calculate_atr_series = _b.calculate_atr_series
    check_live_setup = _b.check_live_setup
    get_daily_equity_guard = _b.get_daily_equity_guard
    cancel_open_orders_for_symbol = _b.cancel_open_orders_for_symbol
    flatten_position_for_symbol = _b.flatten_position_for_symbol
    calculate_safe_qty = _b.calculate_safe_qty
    append_execution_journal = _b.append_execution_journal
    estimate_total_open_exposure = _b.estimate_total_open_exposure
    projected_exposure_exceeds_cap = _b.projected_exposure_exceeds_cap
    get_trading_client = _b.get_trading_client
    submit_alpaca_bracket_order = _b.submit_alpaca_bracket_order
    _extract_bracket_leg_ids = _b._extract_bracket_leg_ids
    _metadata_journal_kwargs = _b._metadata_journal_kwargs
    _signal_bar_close_time = _b._signal_bar_close_time
    wait_for_order_terminal_or_timeout = _b.wait_for_order_terminal_or_timeout
    get_open_position = _b.get_open_position
    get_open_orders = _b.get_open_orders
    get_orders_for_protection = _b.get_orders_for_protection
    print_alpaca_position = _b.print_alpaca_position
    print_alpaca_orders = _b.print_alpaca_orders
    get_recent_fill_activities = _b.get_recent_fill_activities
    print_recent_fill_activities = _b.print_recent_fill_activities
    _classify_protection = _b._classify_protection
    check_and_protect = _b.check_and_protect
    get_order_by_client_order_id = _b.get_order_by_client_order_id
    safety_latch = _b.safety_latch

    if EMERGENCY_STOP:
        print("[EMERGENCY STOP ACTIVE]")
        return {"status": "stopped"}

    pending = state["pending_orders"].get(symbol)
    if pending is None:
        return None

    # Fail-closed on a degraded state load: if the on-disk state was
    # unreadable this run, we don't know the real cooldowns / reset flags /
    # last-submitted bars, so we must not open a new entry. Protective stops
    # and flatten do NOT route through here, so position protection and exits
    # still work while degraded.
    if not state_is_trusted(state):
        print(f"[STATE] state_untrusted; {symbol} new entry blocked (degraded state load)")
        return {"status": "state_untrusted_block"}

    # ---- Frozen strategy identity (read ONLY from the pending record) -----
    # The epoch was captured when this entry was QUEUED. Re-reading current
    # config here would stamp the trade with an epoch it was never planned
    # under, because a pending order may wait up to MAX_PENDING_AGE_HOURS.
    #
    # A legacy pending queued before this field existed carries no epoch. It
    # stays BLANK - never back-filled from current config, never invented. The
    # entry executes normally (paper safety semantics are unchanged); the
    # resulting trade is simply excluded from current-epoch readiness, because
    # a blank epoch matches no epoch. Fail closed for MEMBERSHIP, not for
    # EXECUTION. Bounded to one line per fill.
    PENDING_STRATEGY_EPOCH_ID = str(pending.get("strategy_epoch_id") or "")
    PENDING_STRATEGY_EPOCH_SINCE_UTC = str(
        pending.get("strategy_epoch_since_utc") or "")
    # The pending's OWN frozen value. The fallback reads the same record under
    # the key name used before this field was renamed - that is this record's
    # own snapshot, not an inference from current config. A pending carrying
    # neither key yields "", which stays blank all the way through: an
    # unprovable identity is never reconstructed.
    PENDING_CONFIG_IDENTITY = str(
        pending.get("strategy_epoch_config_identity")
        or pending.get("config_identity")
        or "")
    # Owning trading session, frozen at queue time. Same rule: blank stays
    # blank and is never reconstructed from whatever session is current now.
    PENDING_SESSION_CLOSE = str(pending.get("pending_session_close_utc") or "")
    if not PENDING_STRATEGY_EPOCH_ID:
        print(
            f"[EPOCH WARN] {symbol} pending has no stamped strategy epoch "
            f"(queued before epoch stamping); stamping blank - this trade is "
            f"excluded from current-epoch readiness and is NOT assigned the "
            f"current epoch"
        )

    # Safety net for state files that pre-date the B-tier trade-enabled
    # gate: if B-tier trading is currently disabled, drop a queued B-tier
    # pending instead of submitting it to Alpaca.
    if pending.get("setup_rank") == "B" and not B_TIER_TRADE_ENABLED:
        print(
            f"[ENTRY BLOCK] {symbol} B-tier trading disabled; "
            f"signal logged only"
        )
        del state["pending_orders"][symbol]
        return {"status": "rejected_b_tier_disabled"}

    # ---- Durable generation barrier (P0) --------------------------------
    # An entry queued before a safety event must never execute after one. The
    # barrier lives outside this state file, so neither a failed quarantine
    # write nor deletion of the latch file can make a stale entry executable.
    # Missing / corrupt / unreadable barrier state blocks execution outright,
    # and legacy unstamped entries are rejected and quarantined.
    from state import entry_barrier, paper_state as _paper_state
    try:
        _generation = entry_barrier.require_generation()
    except entry_barrier.GenerationUnavailable as e:
        print(f"[ENTRY BLOCK] {symbol} generation barrier unavailable: {e}")
        append_execution_journal(
            "PENDING_BLOCKED_GENERATION", symbol,
            direction=pending.get("direction", ""),
            status="rejected_generation_state", reason=e.status,
            reason_detail=e.detail,
        )
        return {"status": "generation_state_block", "reason": e.status}

    _stamped = pending.get("entry_generation")
    if _stamped != _generation:
        print(
            f"[ENTRY BLOCK] {symbol} pending entry is stale "
            f"(stamp={str(_stamped)[:8] or 'UNSTAMPED'} current={_generation[:8]}); "
            f"rejecting and quarantining"
        )
        append_execution_journal(
            "PENDING_REJECTED_STALE_GENERATION", symbol,
            direction=pending.get("direction", ""),
            status="rejected_stale_generation",
            setup_rank=pending.get("setup_rank", ""),
            reason="stale_entry_generation",
            reason_detail=f"stamp={_stamped!r} current={_generation}",
        )
        _paper_state.quarantine_pending_entries(
            state, f"stale_entry_generation:{symbol}"
        )
        return {"status": "stale_generation_block"}

    # ---- Same-session ownership (authoritative broker calendar) ----------
    # A pending is SAME-SESSION ONLY: it may fill on a later execution
    # opportunity in the session that queued it, never in a later one. Placed
    # here - AFTER the structural barriers (untrusted state, B-tier
    # eligibility, generation) and BEFORE the wall-clock age gate - for one
    # specific reason: an UNKNOWN session must stop evaluation outright. If it
    # merely fell through, a transient broker-clock outage would let the
    # wall-clock age gate delete the pending, destroying legitimate intent by
    # the back door. The structural barriers stay first because a stale or
    # quarantined generation is a stronger disqualification than session age.
    _frozen_session = normalize_utc(pending.get("pending_session_close_utc"))
    _current_session, _session_is_open, _session_detail = current_market_session()

    if _current_session is None:
        # UNKNOWN, which is NOT "ended". Retain the pending, submit nothing,
        # and stop here so no later gate can act on an unproven session.
        print(
            f"[PENDING BLOCK] {symbol} trading session identity unknown; "
            f"pending RETAINED and no order submitted ({_session_detail})"
        )
        append_execution_journal(
            "PENDING_BLOCKED_SESSION_UNKNOWN", symbol,
            direction=pending.get("direction", ""),
            status="blocked_session_unknown",
            setup_rank=pending.get("setup_rank", ""),
            signal_bar_time=pending.get("signal_date", ""),
            pending_session_close_utc=str(
                pending.get("pending_session_close_utc") or ""),
            reason="session_identity_unknown", reason_detail=_session_detail,
        )
        return {"status": "session_unknown_block", "reason": _session_detail}

    def _expire_pending(event, status, reason, reason_detail, result_status):
        """Terminal pending expiry: mutate -> persist -> journal, in that order.

        A terminal row must never claim an expiry the persisted state does not
        reflect. If the save fails the in-memory removal is rolled back and a
        distinct PENDING_EXPIRE_PERSIST_FAILED row is written instead, so the
        next run re-evaluates a pending that genuinely still exists rather than
        acting on a phantom expiry. This mirrors the rollback convention
        queue_pending_paper_order already uses for the inverse transition.

        Journal-append failure after a durable save follows the project's
        existing policy: append_execution_journal swallows and prints
        [JOURNAL WARN] because logging must never break trading. The state
        transition stands - it is already durable - and the run continues; no
        silent recovery is invented here.
        """
        removed = state["pending_orders"].pop(symbol)
        frozen_session_text = str(removed.get("pending_session_close_utc") or "")
        if not _paper_state.save_paper_trade_state(state):
            state["pending_orders"][symbol] = removed        # roll back
            print(
                f"[PENDING EXPIRE BLOCKED] {symbol} {reason}: the paper state "
                f"could not be persisted; the pending is RETAINED and no "
                f"expiry is claimed"
            )
            append_execution_journal(
                "PENDING_EXPIRE_PERSIST_FAILED", symbol,
                direction=removed.get("direction", ""),
                status="expiry_persist_failed",
                setup_rank=removed.get("setup_rank", ""),
                signal_bar_time=removed.get("signal_date", ""),
                pending_session_close_utc=frozen_session_text,
                reason="paper_state_persist_failed",
                reason_detail=f"attempted={reason}",
            )
            return {"status": "expiry_persist_failed", "attempted": reason}

        append_execution_journal(
            event, symbol,
            direction=removed.get("direction", ""),
            status=status,
            setup_rank=removed.get("setup_rank", ""),
            signal_bar_time=removed.get("signal_date", ""),
            strategy_epoch_id=removed.get("strategy_epoch_id", ""),
            strategy_epoch_config_identity=removed.get(
                "strategy_epoch_config_identity", ""),
            pending_session_close_utc=frozen_session_text,
            reason=reason, reason_detail=reason_detail,
        )
        return {"status": result_status}

    if _frozen_session is None:
        # Legacy / unprovable ownership. Never inferred from today's session:
        # an unprovable owner is expired, not adopted.
        print(
            f"[PENDING EXPIRE] {symbol} no owning session recorded "
            f"(legacy pending); expiring rather than adopting the current "
            f"session {_current_session.isoformat()}"
        )
        return _expire_pending(
            "PENDING_EXPIRED_LEGACY_NO_SESSION", "expired_legacy_no_session",
            "legacy_pending_no_session",
            f"current_session={_current_session.isoformat()}",
            "rejected_legacy_no_session")

    if _frozen_session != _current_session:
        # The owning session has been replaced. Compared as INSTANTS, so a
        # different textual rendering of the same close is not a mismatch.
        print(
            f"[PENDING EXPIRE] {symbol} owning session ended: "
            f"queued_for_session_close={_frozen_session.isoformat()} "
            f"current_session_close={_current_session.isoformat()}"
        )
        return _expire_pending(
            "PENDING_EXPIRED_SESSION_ENDED", "expired_session_ended",
            "session_ended",
            (f"queued_session_close={_frozen_session.isoformat()} "
             f"current_session_close={_current_session.isoformat()}"),
            "rejected_session_ended")

    # Same session. is_open is deliberately NOT consulted here - a mid-session
    # halt leaves the session intact, and the market-open gate further down
    # blocks the submission while preserving the pending.

    candle_time = candle["date"]
    signal_time = pending["signal_date"]

    signal_dt = datetime.datetime.fromisoformat(signal_time)
    candle_dt = datetime.datetime.fromisoformat(candle_time)

    if signal_dt.tzinfo is None:
        signal_dt = signal_dt.replace(tzinfo=datetime.timezone.utc)
    if candle_dt.tzinfo is None:
        candle_dt = candle_dt.replace(tzinfo=datetime.timezone.utc)

    now_dt = datetime.datetime.now(datetime.timezone.utc)
    pending_age_hours = (now_dt - signal_dt).total_seconds() / 3600

    print(
        f"[PENDING AGE] {symbol} age={pending_age_hours:.1f}h "
        f"signal={signal_time} candle={candle_time}"
    )
    if pending_age_hours > MAX_PENDING_AGE_HOURS:
        # Intraday backstop, unchanged in threshold and in its signal-time
        # basis. It previously deleted the pending with no durable record at
        # all; the journal row below closes that silent-drop gap so every
        # expiry is machine-readable.
        print(
            f"[PENDING CANCEL] {symbol} too old: "
            f"age={pending_age_hours:.1f}h limit={MAX_PENDING_AGE_HOURS}h"
        )
        return _expire_pending(
            "PENDING_EXPIRED_AGE", "expired_age", "pending_too_old",
            (f"age_hours={pending_age_hours:.4f} "
             f"limit_hours={MAX_PENDING_AGE_HOURS}"),
            "rejected_pending_too_old")

    # ---- Live-readiness gate (NEW ENTRIES only) ------------------------
    # Enforce the pre-live thresholds (MIN_TRADES / MIN_EXPECTANCY_R /
    # MAX_BACKTEST_DD) before any real-money entry reaches the broker. Paper
    # mode is unaffected. Placed AFTER the MAX_PENDING_AGE_HOURS age-out so a
    # live-but-not-ready pending still expires normally instead of being
    # pinned forever (and then firing on a stale signal once readiness
    # clears). The pending is otherwise kept so it resumes within its age
    # window. Protective stops / flatten are never gated by this — only
    # fresh entries.
    _entries_ok, _entry_reasons = live_entries_allowed()
    if not _entries_ok:
        print(
            f"[LIVE READINESS BLOCK] {symbol} entry suppressed: "
            f"{'; '.join(_entry_reasons)}"
        )
        return {"status": "live_readiness_block", "reasons": _entry_reasons}

    # Hard safety rule: NEVER submit a new entry order outside RTH,
    # regardless of `USE_MARKET_HOURS_FILTER`. The flag remains for the
    # softer pre-checks elsewhere; this gate is the immovable one.
    # Protective stop and flatten submissions deliberately do NOT route
    # through here, so they continue to work after-hours.
    market_open, reason = is_us_market_open_now()
    if not market_open:
        print(
            f"[ENTRY BLOCK] {symbol} market closed; "
            f"no new entry orders allowed ({reason})"
        )
        return None

    if candle_time == signal_time:
        return None

    if state["last_submitted_bar_time"].get(symbol) == candle_time:
        print(f"[DUPLICATE BLOCK] {symbol}")
        return {"status": "duplicate_block"}

    direction = pending["direction"]
    atr_sig = pending.get("atr_at_signal")
    cd = state["cooldown_remaining"].get(symbol, 0)
    setup_rank = pending.get("setup_rank", "A")

    reset_ok = (
        (direction == "BUY" and state["buy_reset"].get(symbol, True))
        or (direction == "SELL" and state["sell_reset"].get(symbol, True))
    )

    if cd > 0 or atr_sig is None or atr_sig <= 0 or not reset_ok:
        del state["pending_orders"][symbol]
        return None

    # Single snapshot — both checks hit Alpaca, so do them once and reuse.
    already_has_position = has_open_position(symbol)
    already_has_order = has_open_order(symbol)

    if already_has_position or already_has_order:
        print(f"[HARD BLOCK] {symbol} already active → SKIP")
        del state["pending_orders"][symbol]
        return {"status": "blocked_existing_position_or_order"}

    open_p = candle["open"]
    modeled_entry = pending.get("modeled_entry")

    size_mult = 1.0
    if setup_rank == "B":
        size_mult *= B_TIER_SIZE_MULT

    if modeled_entry is not None and atr_sig > 0:
        gap_size = abs(open_p - modeled_entry)
        drift_pct = gap_size / modeled_entry if modeled_entry > 0 else 0.0

        if drift_pct > MAX_ENTRY_DRIFT_PCT:
            print(f"[ALPACA CANCEL] {symbol} drift_pct too high: {drift_pct:.4f}")
            del state["pending_orders"][symbol]
            return {"status": "rejected_drift_pct"}

        if gap_size > MAX_ENTRY_DRIFT_ATR * atr_sig:
            print(f"[ALPACA CANCEL] {symbol} drift_atr too high: {gap_size:.4f}")
            del state["pending_orders"][symbol]
            return {"status": "rejected_drift_atr"}

        if gap_size > 0.60 * atr_sig:
            del state["pending_orders"][symbol]
            print(f"[ALPACA CANCEL] {symbol} gap too large")
            return None
        elif gap_size > 0.40 * atr_sig:
            size_mult *= 0.5

    buf = get_execution_buffer(open_p)
    entry_price = open_p + buf if direction == "BUY" else open_p - buf
    sl_price, tp_price = _compute_sl_tp(direction, entry_price, atr_sig)
    risk_per_unit = abs(entry_price - sl_price)

    try:
        acct = get_alpaca_account_snapshot()
        account_equity = acct["equity"]
        buying_power = acct["buying_power"]
        account_cash = acct["cash"]
    except Exception as e:
        print(f"[ALPACA ERROR] {symbol} get_account failed: {type(e).__name__}:{e}")
        return None

    # Fresh validation before submitting old/weekend pending order.
    try:
        fresh_candles = fetch_candles(symbol, force_refresh=True)

        # FAIL-CLOSED data gate: if the preferred source (Alpaca in paper/live)
        # did not return fresh, valid data this run, do NOT open a new entry and
        # do NOT silently substitute another source. Protective stops / flatten
        # do not route through here, so position protection still works. The
        # pending is kept (not deleted) so it can retry once data recovers, and
        # it ages out via the MAX_PENDING_AGE_HOURS check above.
        _data_ok, _data_reason = data_is_entry_safe(symbol)
        if not _data_ok:
            print(
                f"[DATA] {symbol} entry blocked: signal data not entry-safe "
                f"({_data_reason}); not falling back to another source"
            )
            return {"status": "stale_data_block", "reason": _data_reason}

        fresh_prices = [c.get("adjusted_close", c["close"]) for c in fresh_candles]
        fresh_ema50s = calculate_ema_series(fresh_prices, 50)
        fresh_ema200s = calculate_ema_series(fresh_prices, 200)
        fresh_rsis = calculate_rsi_series(fresh_prices, 14)
        fresh_atrs = calculate_atr_series(fresh_candles, ATR_PERIOD)

        fresh_setup = check_live_setup(
            fresh_candles,
            fresh_ema50s,
            fresh_ema200s,
            fresh_rsis,
            fresh_atrs,
            balance=account_equity,
        )

        if fresh_setup is None or fresh_setup["direction"] != direction:
            print(f"[PENDING CANCEL] {symbol} old pending invalid after fresh validation")
            del state["pending_orders"][symbol]
            return {"status": "rejected_stale_pending"}

    except Exception as e:
        print(f"[PENDING VALIDATION ERROR] {symbol}: {type(e).__name__}:{e}")
        if symbol in state["pending_orders"]:
            del state["pending_orders"][symbol]
        return {"status": "validation_failed"}

    daily_ok, daily_dd_pct = get_daily_equity_guard(state, account_equity)

    if not daily_ok:
        print(f"[KILL SWITCH TRIGGERED] {symbol} daily_dd={daily_dd_pct:.2%}")

        cancel_open_orders_for_symbol(symbol)
        flatten_position_for_symbol(symbol)

        return {"status": "killed_daily_dd"}

    effective_risk_pct = RISK_PER_TRADE * size_mult

    if GO_LIVE:
        effective_risk_pct *= LIVE_RISK_MULTIPLIER

    # micro_live cap: in micro_live mode the per-trade risk is hard-clamped to
    # the tiny ceiling from config (micro_live.max_risk_per_trade). Applied only
    # in real-order modes; dormant in paper/shadow_live. Belt-and-braces clamp
    # so a real micro_live order can never exceed the configured micro risk even
    # if RISK_PER_TRADE/size_mult/LIVE_RISK_MULTIPLIER would compute higher.
    _mode_pol = live_gates.mode_policy(TRADING_MODE, _CFG)
    if _mode_pol["real_orders"] and _mode_pol["risk_per_trade_cap"] is not None:
        _cap = float(_mode_pol["risk_per_trade_cap"])
        if effective_risk_pct > _cap:
            print(f"[{TRADING_MODE.upper()} RISK CAP] {symbol} effective_risk_pct "
                  f"{effective_risk_pct:.5f} -> capped at {_cap:.5f}")
            effective_risk_pct = _cap

    qty, risk_amount, stop_distance_used, final_notional = calculate_safe_qty(
        equity=account_equity,
        buying_power=buying_power,
        entry_price=entry_price,
        stop_price=sl_price,
        risk_pct=effective_risk_pct,
        max_position_pct=MAX_POSITION_PCT,
        min_stop_pct=MIN_STOP_PCT,
    )

    print(f"""
    [FINAL CHECK]
    symbol={symbol}
    direction={direction}
    entry={entry_price}
    sl={sl_price}
    tp={tp_price}
    qty={qty}
    notional={final_notional}
    risk={risk_amount}
    """)

    print(
        f"[RISK CHECK] {symbol} equity={account_equity:.2f} cash={account_cash:.2f} "
        f"buying_power={buying_power:.2f} entry={entry_price:.2f} sl={sl_price:.2f} "
        f"raw_risk_per_unit={risk_per_unit:.4f} used_stop_distance={stop_distance_used:.4f} "
        f"risk_pct={effective_risk_pct:.4f} risk_amount={risk_amount:.2f} "
        f"qty={qty} notional={final_notional:.2f}"
    )

    if qty < 1:
        print(f"[BLOCK] qty < 1 → no trade")

        append_execution_journal(
            "ORDER_BLOCKED",
            symbol,
            direction=direction,
            status="qty_blocked",
            entry=entry_price,
            sl=sl_price,
            tp=tp_price,
            risk_pct=effective_risk_pct,
            risk_amount=risk_amount,
            reason="qty < 1"
        )

        del state["pending_orders"][symbol]
        return {"status": "qty_blocked"}

    total_open_exposure = estimate_total_open_exposure()
    if total_open_exposure is not None:
        projected_exposure = total_open_exposure + final_notional
        max_allowed_exposure = account_equity * MAX_TOTAL_EXPOSURE_PCT

        print(
            f"[EXPOSURE CHECK] {symbol} open_exposure={total_open_exposure:.2f} "
            f"projected={projected_exposure:.2f} cap={max_allowed_exposure:.2f}"
        )

        if projected_exposure_exceeds_cap(
            total_open_exposure, final_notional,
            account_equity, MAX_TOTAL_EXPOSURE_PCT,
        ):
            print(f"[HARD BLOCK] exposure exceeded")
            del state["pending_orders"][symbol]
            return {"status": "exposure_block"}

    sig_token = "".join(ch for ch in signal_time if ch.isalnum())
    bar_token = "".join(ch for ch in candle_time if ch.isalnum())
    # Deterministic, retry-stable entry episode. Two processes that read the
    # same pending entry on the same bar under the same generation derive the
    # SAME episode id and the SAME client_order_id; a different signal time,
    # bar, or generation derives a different one.
    entry_episode = entry_barrier.entry_episode_id(
        STRATEGY_VERSION, symbol, direction, signal_time, candle_time, _generation
    )
    client_order_id = (
        f"{STRATEGY_VERSION}_{symbol}_{direction}_"
        f"sig{sig_token}_bar{bar_token}_g{_generation[:8]}"
    )

    if qty * entry_price > buying_power:
        print(f"[BLOCK] Not enough buying power")
        del state["pending_orders"][symbol]
        return {"status": "bp_block"}

    if direction == "SELL":
        try:
            asset = get_trading_client().get_asset(symbol)
            if not getattr(asset, "shortable", False):
                print(f"[SHORT BLOCK] {symbol} is not shortable")
                del state["pending_orders"][symbol]
                return {"status": "not_shortable"}
        except Exception as e:
            print(f"[SHORT CHECK ERROR] {symbol}: {type(e).__name__}:{e}")
            if symbol in state["pending_orders"]:
                del state["pending_orders"][symbol]
            return {"status": "short_check_failed"}

    # ---- Bracket entry --------------------------------------------------
    # New behavior: submit a real Alpaca bracket so TP/SL are broker-side
    # OCO children, not in-process polled targets. If the bracket cannot
    # be submitted (TP/SL missing, broker rejects, network error), abort
    # the entry rather than open a position with no TP attached.
    if tp_price is None or sl_price is None:
        print(
            f"[BRACKET FALLBACK BLOCKED] {symbol} "
            f"reason=tp_or_sl_missing tp={tp_price} sl={sl_price}; "
            f"refusing to open position without broker-side bracket"
        )
        append_execution_journal(
            "BRACKET_FALLBACK_BLOCKED",
            symbol,
            direction=direction,
            status="aborted",
            qty=qty,
            entry=entry_price,
            sl=sl_price,
            tp=tp_price,
            reason="tp_or_sl_missing",
            client_order_id=client_order_id,
        )
        if symbol in state["pending_orders"]:
            del state["pending_orders"][symbol]
        return {"status": "bracket_blocked_missing_tp_sl"}

    print(
        f"[BRACKET SUBMIT] {symbol} qty={qty} entry={entry_price:.2f} "
        f"side={direction} tp={tp_price:.2f} sl={sl_price:.2f} "
        f"client_id={client_order_id}"
    )

    def _broker_order_for_episode():
        """(found, order_or_None) for the deterministic client_order_id.

        Raises nothing: returns found=None when the broker could not be asked,
        which the caller must treat as UNVERIFIABLE (never as "no order").
        """
        try:
            order = get_order_by_client_order_id(client_order_id)
            return (order is not None), order
        except Exception as e:
            msg = str(e).lower()
            if "not found" in msg or "404" in msg:
                return False, None
            print(f"[ENTRY] {symbol} broker lookup by client_order_id failed: "
                  f"{type(e).__name__}:{e}")
            return None, None

    def _reconcile_entry():
        """Authoritative in-lock duplicate check + WRITE-AHEAD PREPARE.

        Serialization alone does not prevent duplicates: two processes can take
        the lock one after the other and each submit the same pending entry.
        This is the mechanism that stops that - the second process observes the
        first's persisted episode (or its broker order) and returns an
        idempotent non-submission result. A duplicate-client_order_id rejection
        from the broker is only a backstop.

        A durable PREPARED record is written BEFORE the broker is called, so a
        crash between the write and the acknowledgement is always discoverable.
        """
        # AUTHORITATIVE generation revalidation, inside the same environment
        # mutation lock that guards the broker submit. The early check above is
        # advisory only: ~290 lines of sizing and broker I/O run in between, and
        # a peer process can engage a critical entry block (which advances the
        # generation) in that window. Nothing may be PREPARED or submitted
        # against a generation that has since moved.
        try:
            live_generation = entry_barrier.require_generation()
        except entry_barrier.GenerationUnavailable as e:
            print(f"[ENTRY BLOCK] {symbol} generation state unavailable inside "
                  f"the submission lock: {e}")
            return {"status": "generation_state_block", "reason": e.status,
                    "episode": entry_episode}

        current_stamp = state["pending_orders"].get(symbol, {}).get(
            "entry_generation") if symbol in state["pending_orders"] else _stamped
        if live_generation != _generation or current_stamp != live_generation:
            print(f"[ENTRY BLOCK] {symbol} generation changed inside the "
                  f"submission lock (entry={str(_generation)[:8]} "
                  f"live={live_generation[:8]} stamp={str(current_stamp)[:8]}); "
                  f"rejecting and quarantining")
            append_execution_journal(
                "PENDING_REJECTED_STALE_GENERATION", symbol,
                direction=direction, status="rejected_stale_generation_in_lock",
                reason="stale_entry_generation_in_lock",
                reason_detail=(f"entry={_generation} live={live_generation} "
                               f"stamp={current_stamp}"),
            )
            _paper_state.quarantine_pending_entries(
                state, f"stale_entry_generation_in_lock:{symbol}")
            return {"status": "stale_generation_block", "episode": entry_episode}

        # The episode id must have been derived from the SAME generation.
        expected_episode = entry_barrier.entry_episode_id(
            STRATEGY_VERSION, symbol, direction, signal_time, candle_time,
            live_generation)
        if expected_episode != entry_episode:
            print(f"[ENTRY BLOCK] {symbol} episode id was derived from a "
                  f"different generation; refusing to submit")
            return {"status": "stale_generation_block", "episode": entry_episode}

        recorded = entry_barrier.episode_status(entry_episode)

        if recorded == entry_barrier.LEDGER_UNREADABLE:
            # RISK_INCREASING_ENTRY + unprovable non-duplication == block. This
            # is deliberately NOT reported as "already submitted".
            print(f"[ENTRY BLOCK] {symbol} episode ledger unreadable; cannot "
                  f"prove this entry is not a duplicate")
            return {"status": "ledger_unreadable_block", "episode": entry_episode}

        if recorded in entry_barrier.RESOLVED_STATES:
            print(f"[ENTRY IDEMPOTENT] {symbol} episode {entry_episode} already "
                  f"{recorded}; not submitting again")
            return {"status": "already_submitted", "episode": entry_episode,
                    "episode_status": recorded, "client_order_id": client_order_id}

        if recorded in entry_barrier.IN_FLIGHT_STATES:
            # A previous attempt (possibly a crashed one) already reached at
            # least PREPARED. Reconcile against the broker; never resubmit blind.
            found, _order = _broker_order_for_episode()
            if found is True:
                entry_barrier.record_episode(
                    entry_episode, entry_barrier.STATE_SUBMITTED_VERIFIED,
                    symbol=symbol, client_order_id=client_order_id,
                    recovered="restart_reconciliation")
                print(f"[ENTRY IDEMPOTENT] {symbol} episode {entry_episode} was "
                      f"{recorded}; broker confirms the order exists - recovered "
                      f"without resubmitting")
                return {"status": "recovered_existing_order",
                        "episode": entry_episode, "client_order_id": client_order_id}
            if found is None:
                _fail_unknown("broker unreadable while reconciling "
                              f"{recorded} episode")
                return {"status": entry_barrier.STATE_OUTCOME_UNKNOWN,
                        "episode": entry_episode}
            # found is False: PREPARED but the order never reached the broker.
            print(f"[ENTRY] {symbol} episode {entry_episode} was {recorded} but "
                  f"no broker order exists; safe to submit exactly once")

        try:
            if get_open_position(symbol) is not None:
                print(f"[ENTRY IDEMPOTENT] {symbol} broker already holds a "
                      f"position; not submitting a new entry")
                return {"status": "already_positioned", "episode": entry_episode}
            if get_open_orders(symbol):
                print(f"[ENTRY IDEMPOTENT] {symbol} broker already has a working "
                      f"order; not submitting a new entry")
                return {"status": "already_working", "episode": entry_episode}
        except Exception as e:
            # Fail closed: unverifiable broker state is never a licence to add risk.
            print(f"[ENTRY BLOCK] {symbol} entry reconciliation failed: "
                  f"{type(e).__name__}:{e}")
            return {"status": "reconcile_failed",
                    "reason": f"{type(e).__name__}:{e}"}

        # WRITE-AHEAD: durable PREPARED before the broker is touched.
        if not entry_barrier.record_episode(
                entry_episode, entry_barrier.STATE_PREPARED, symbol=symbol,
                client_order_id=client_order_id):
            print(f"[ENTRY BLOCK] {symbol} could not persist PREPARED; refusing "
                  f"to submit an entry whose outcome could not be recorded")
            return {"status": "prepare_persist_failed", "episode": entry_episode}
        return None

    def _fail_unknown(detail):
        """Unverifiable submission outcome -> THE shared critical entry block."""
        entry_barrier.record_episode(
            entry_episode, entry_barrier.STATE_OUTCOME_UNKNOWN, symbol=symbol,
            client_order_id=client_order_id, detail=str(detail))
        print(f"[CRITICAL] {symbol} SUBMISSION_OUTCOME_UNKNOWN: {detail}")
        block = safety_latch.critical_entry_block(
            symbol, entry_barrier.STATE_OUTCOME_UNKNOWN,
            f"{client_order_id}: {detail}", state=state)
        append_execution_journal(
            "SUBMISSION_OUTCOME_UNKNOWN", symbol, direction=direction,
            status=entry_barrier.STATE_OUTCOME_UNKNOWN, qty=qty,
            client_order_id=client_order_id,
            reason="entry_submission_outcome_unverifiable", reason_detail=str(detail),
        )
        return block

    def _persist_submitted(result):
        """Post-submit durable transition. Runs holding the mutation lock.

        A persistence failure here is NOT an ordinary success with a warning:
        we go back to the broker by deterministic client_order_id and either
        recover the state or record SUBMISSION_OUTCOME_UNKNOWN and latch.
        """
        broker_id = getattr(result, "id", None)
        if entry_barrier.record_episode(
                entry_episode, entry_barrier.STATE_BROKER_SUBMITTED, symbol=symbol,
                client_order_id=client_order_id, broker_order_id=broker_id or ""):
            entry_barrier.record_episode(
                entry_episode, entry_barrier.STATE_CONSUMED, symbol=symbol,
                client_order_id=client_order_id, broker_order_id=broker_id or "")
            return

        print(f"[CRITICAL] {symbol} post-submit persistence FAILED; verifying "
              f"the submission against the broker by client_order_id")
        found, _order = _broker_order_for_episode()
        if found is True:
            if entry_barrier.record_episode(
                    entry_episode, entry_barrier.STATE_SUBMITTED_VERIFIED,
                    symbol=symbol, client_order_id=client_order_id,
                    recovered="post_submit_persist_retry"):
                print(f"[ENTRY] {symbol} recovered: broker confirms the order "
                      f"and the state was persisted on retry")
                return
            _fail_unknown("broker confirmed the order but the local state could "
                          "not be persisted")
            return
        if found is None:
            _fail_unknown("post-submit persistence failed and the broker could "
                          "not be queried by client_order_id")
            return
        _fail_unknown("post-submit persistence failed and the broker reports no "
                      "such order")

    try:
        order = submit_alpaca_bracket_order(
            symbol=symbol,
            side=direction,
            qty=qty,
            tp_price=tp_price,
            sl_price=sl_price,
            client_order_id=client_order_id,
            guard={"reconcile": _reconcile_entry, "on_success": _persist_submitted},
        )
        if isinstance(order, dict):
            # Idempotent non-submission from the in-lock reconciliation.
            if symbol in state["pending_orders"]:
                del state["pending_orders"][symbol]
            append_execution_journal(
                "ENTRY_IDEMPOTENT_SKIP", symbol, direction=direction,
                status=order.get("status", "skipped"), qty=qty,
                client_order_id=client_order_id,
                reason="entry_episode_already_resolved",
                reason_detail=f"episode={entry_episode} {order}",
            )
            return {"status": order.get("status", "already_submitted"),
                    "symbol": symbol, "episode": entry_episode}
        if order is None or getattr(order, "id", None) is None:
            print(f"[BRACKET FALLBACK BLOCKED] {symbol} reason=parent_id_missing")
            append_execution_journal(
                "BRACKET_FALLBACK_BLOCKED",
                symbol,
                direction=direction,
                status="aborted",
                qty=qty,
                entry=entry_price,
                sl=sl_price,
                tp=tp_price,
                reason="parent_id_missing",
                client_order_id=client_order_id,
            )
            if symbol in state["pending_orders"]:
                del state["pending_orders"][symbol]
            return {"status": "bracket_submit_failed"}

    except Exception as e:
        msg = str(e).lower()
        print(f"[ALPACA ERROR] {symbol} bracket submit failed: {type(e).__name__}:{e}")

        if "insufficient buying power" in msg:
            if symbol in state["pending_orders"]:
                del state["pending_orders"][symbol]
            print(f"[ALPACA DROP] {symbol} pending removed due to insufficient buying power")
            append_execution_journal(
                "BRACKET_FALLBACK_BLOCKED",
                symbol,
                direction=direction,
                status="rejected_buying_power",
                qty=qty,
                entry=entry_price,
                sl=sl_price,
                tp=tp_price,
                reason="insufficient_buying_power",
                client_order_id=client_order_id,
            )
            return {"status": "rejected_buying_power"}

        if symbol in state["pending_orders"]:
            del state["pending_orders"][symbol]
        append_execution_journal(
            "BRACKET_FALLBACK_BLOCKED",
            symbol,
            direction=direction,
            status="submit_exception",
            qty=qty,
            entry=entry_price,
            sl=sl_price,
            tp=tp_price,
            reason=f"{type(e).__name__}:{e}",
            client_order_id=client_order_id,
        )
        return {"status": "bracket_submit_failed"}

    state["last_submitted_bar_time"][symbol] = candle_time
    state["last_client_order_id"][symbol] = client_order_id
    # Bracket trades have a broker-side TP child; do NOT populate
    # active_tp_price for them. That map is reserved for legacy
    # stop-only positions opened before this refactor, so the in-process
    # manager only fires on those legacy holdovers.
    state.get("active_tp_price", {}).pop(symbol, None)
    del state["pending_orders"][symbol]

    parent_order_id = getattr(order, "id", None)
    tp_order_id, sl_order_id = _extract_bracket_leg_ids(order)

    print(
        f"[BRACKET ACTIVE] {symbol} parent_id={parent_order_id} "
        f"tp_order_id={tp_order_id or 'pending'} "
        f"sl_order_id={sl_order_id or 'pending'} "
        f"qty={qty} tp={tp_price:.2f} sl={sl_price:.2f}"
    )

    # Carry the entry-time signal metadata onto ORDER_SUBMITTED. Previously
    # setup_rank lived only in PENDING_QUEUED's `reason` string and the
    # exporter had to re-pair by adjacency, which silently failed when an
    # ORDER_BLOCKED row sat between PENDING_QUEUED and ORDER_SUBMITTED.
    # Writing setup_rank / atr_at_signal / signal_bar_time here makes the
    # join O(1) keyed on client_order_id and removes the data loss source.
    risk_per_share = (
        abs(entry_price - sl_price)
        if entry_price is not None and sl_price is not None
        else ""
    )
    signal_bar_time = pending.get("signal_date", "") if pending else ""
    hour_of_day = ""
    try:
        if signal_bar_time:
            sdt = datetime.datetime.fromisoformat(signal_bar_time)
            if sdt.tzinfo is None:
                sdt = sdt.replace(tzinfo=datetime.timezone.utc)
            hour_of_day = sdt.hour
    except (ValueError, TypeError):
        hour_of_day = ""

    # Stage 4A: carry the entry-time setup metadata onto ORDER_SUBMITTED so
    # the exporter can join it by client_order_id. signal_bar_time stays
    # authoritative from the pending signal_date (used elsewhere); the close
    # time is derived from it so both columns describe the same bar.
    meta_kwargs = _metadata_journal_kwargs(pending.get("metadata", {}) if pending else {})
    meta_kwargs["signal_bar_time"] = signal_bar_time
    if not meta_kwargs.get("signal_bar_close_time"):
        meta_kwargs["signal_bar_close_time"] = _signal_bar_close_time(signal_bar_time)

    # Audit line: which strategy identity actually PLANNED this trade. Purely
    # descriptive - config_identity is evidence, never permission, and nothing
    # branches on it.
    print(
        f"[EPOCH] {symbol} planned under epoch="
        f"{PENDING_STRATEGY_EPOCH_ID or '(none)'} "
        f"since={PENDING_STRATEGY_EPOCH_SINCE_UTC or '(none)'} "
        f"config_identity={PENDING_CONFIG_IDENTITY[:12] or '(none)'} "
        f"queued_at={pending.get('strategy_epoch_queued_at_utc', '') or '(none)'}"
    )

    append_execution_journal(
        "ORDER_SUBMITTED",
        symbol,
        direction=direction,
        status="submitted",
        qty=qty,
        entry=entry_price,
        sl=sl_price,
        tp=tp_price,
        risk_pct=effective_risk_pct,
        risk_amount=risk_amount,
        notional=final_notional,
        client_order_id=client_order_id,
        alpaca_order_id=getattr(order, "id", None),
        setup_rank=(pending.get("setup_rank", "") if pending else ""),
        atr_at_signal=(pending.get("atr_at_signal", "") if pending else ""),
        hour_of_day=hour_of_day,
        risk_per_share=risk_per_share,
        # Strategy identity FROZEN AT QUEUE TIME and carried through verbatim.
        # Read from the pending record, never from current config, so a config
        # change between queue and fill cannot re-stamp a planned trade.
        strategy_epoch_id=PENDING_STRATEGY_EPOCH_ID,
        # Same frozen value the PENDING_QUEUED row carries. Copied from the
        # pending record, never recomputed here, so the submitted trade proves
        # which configuration planned it even after the config has moved on.
        strategy_epoch_config_identity=PENDING_CONFIG_IDENTITY,
        # Owning session, carried so the lifecycle stays provable after the
        # pending record is deleted below.
        pending_session_close_utc=PENDING_SESSION_CLOSE,
        **meta_kwargs,
    )

    # ---- Post-submission: poll parent terminal state -------------------
    # Brackets attach children on parent fill. We still poll the parent so
    # the journal records canceled/rejected/expired outcomes correctly,
    # and so partial-fill diagnostics surface clearly. We do NOT need to
    # attach a stop here - the SL/TP children are submitted with the
    # parent and adjust to the filled qty automatically (Alpaca re-sizes
    # bracket legs to match the parent's filled portion; check_and_protect
    # will still run next cycle as a belt-and-braces re-classify).
    parent_status = "unknown"
    if parent_order_id is not None:
        _, parent_status = wait_for_order_terminal_or_timeout(
            parent_order_id, symbol, max_attempts=10, sleep_seconds=1,
        )
    else:
        print(f"[ALPACA POST-SUBMIT] {symbol} no parent order id; cannot poll status")

    if parent_status in {"canceled", "rejected", "expired"}:
        print(
            f"[ALPACA POST-SUBMIT] {symbol} bracket parent ended "
            f"status={parent_status}; OCO children auto-canceled by broker"
        )
        append_execution_journal(
            "ORDER_TERMINAL_NO_FILL",
            symbol,
            direction=direction,
            status=parent_status,
            qty=qty,
            client_order_id=client_order_id,
            alpaca_order_id=parent_order_id,
            reason="bracket_parent_terminal_no_fill",
        )
        return {
            "status": parent_status,
            "symbol": symbol,
            "direction": direction,
            "qty": qty,
            "tp": tp_price,
            "sl": sl_price,
            "client_order_id": client_order_id,
            "alpaca_order_id": parent_order_id,
        }

    # Filled / partially_filled / timeout-while-pending: log the post-fill
    # broker view for the run log. The bracket children are already
    # submitted; nothing to attach here.
    try:
        print(
            f"[ALPACA POST-SUBMIT CHECK] {symbol} re-querying after parent "
            f"status={parent_status}"
        )
        post_position = get_open_position(symbol)
        print_alpaca_position(symbol, post_position)
        post_orders = get_open_orders(symbol)
        print_alpaca_orders(symbol, post_orders)
        post_activities = get_recent_fill_activities(symbol, page_size=50)
        print_recent_fill_activities(symbol, post_activities)
    except Exception as e:
        print(f"[ALPACA POST-SUBMIT CHECK ERROR] {symbol}: {type(e).__name__}:{e}")

    # ---- Explicit same-run protection verification ---------------------
    # Do NOT trust that the broker attached the OCO stop. If the parent
    # filled, a position now exists; verify a live protective stop covers
    # it before returning success. This closes the window where a filled
    # bracket could sit unprotected until the next scheduled run (up to an
    # hour on a 1h cadence). Uses the protection-aware order fetch so HELD
    # bracket legs of the (now-filled) parent are visible, and retries a
    # few times to absorb broker eventual-consistency before declaring the
    # position unprotected. recover/flatten is delegated to the existing,
    # already-tested check_and_protect.
    # FAIL-CLOSED. A parent that may have filled leaves a live position; an
    # unverifiable protection state is NOT a normal "submitted" success. Broker
    # read failure, a residual UNKNOWN classification, a raised recovery, or a
    # CRITICAL_UNRESOLVED verdict all latch and return a critical result.
    def _critical(reason, detail):
        print(f"[CRITICAL] {symbol} bracket post-fill protection unresolved "
              f"({reason}: {detail})")
        # THE shared critical entry block: latch + generation invalidation +
        # pending quarantine + journaling. Never a bare latch engage.
        block = safety_latch.critical_entry_block(
            symbol, "critical_protection_unresolved",
            f"bracket_post_fill:{reason}:{detail}", state=state)
        append_execution_journal(
            "CRITICAL_PROTECTION_UNRESOLVED", symbol, direction=direction,
            status="critical_protection_unresolved", qty=qty,
            client_order_id=client_order_id, alpaca_order_id=parent_order_id,
            reason=reason, reason_detail=str(detail),
        )
        return {"status": "critical_protection_unresolved", "symbol": symbol,
                "direction": direction, "qty": qty, "reason": reason,
                "detail": str(detail), "client_order_id": client_order_id,
                "alpaca_order_id": parent_order_id, "critical_block": block}

    verify_pos = None
    verify_orders = []
    prot = "UNKNOWN"
    try:
        for _vattempt in range(1, 4):
            verify_pos = get_open_position(symbol)
            if verify_pos is None:
                # No position (parent didn't fill / already closed) -> nothing
                # to protect.
                break
            verify_orders = get_orders_for_protection(symbol)
            try:
                verify_qty = abs(float(getattr(verify_pos, "qty", 0) or 0))
            except (TypeError, ValueError):
                verify_qty = 0.0
            prot = _classify_protection(verify_orders, position_qty=verify_qty)
            if prot in {"FULLY_PROTECTED", "STOP_ONLY_PROTECTED"}:
                break
            if _vattempt < 3:
                time.sleep(1)
    except Exception as e:
        # Broker position/order state is UNREADABLE. Do NOT blindly flatten a
        # position we cannot see - latch and fail closed.
        return _critical("broker_state_unreadable", f"{type(e).__name__}:{e}")

    if verify_pos is None:
        print(f"[BRACKET PROTECTION VERIFY] {symbol} no position after fill")
        return {"status": "submitted_pending_no_position", "symbol": symbol,
                "direction": direction, "qty": qty, "tp": tp_price,
                "sl": sl_price, "client_order_id": client_order_id,
                "alpaca_order_id": parent_order_id, "tp_order_id": tp_order_id,
                "sl_order_id": sl_order_id, "order_class": "bracket"}

    print(f"[BRACKET PROTECTION VERIFY] {symbol} classification={prot}")

    if prot in {"UNPROTECTED", "UNDERPROTECTED"}:
        print(f"[BRACKET PROTECTION VERIFY] {symbol} {prot} after fill; "
              f"running the verified terminal-state resolver")
        try:
            check_and_protect(symbol, verify_pos, verify_orders, set(), state=state)
        except Exception as e:
            return _critical("recovery_raised", f"{type(e).__name__}:{e}")
        try:
            post_pos = get_open_position(symbol)
            post_orders = get_orders_for_protection(symbol) if post_pos else []
        except Exception as e:
            return _critical("post_recovery_state_unreadable",
                             f"{type(e).__name__}:{e}")
        if post_pos is None:
            return {"status": "flat_verified", "symbol": symbol,
                    "direction": direction, "qty": qty,
                    "client_order_id": client_order_id,
                    "alpaca_order_id": parent_order_id}
        try:
            post_qty = abs(float(getattr(post_pos, "qty", 0) or 0))
        except (TypeError, ValueError):
            post_qty = 0.0
        prot = _classify_protection(post_orders, position_qty=post_qty)
        if prot not in {"FULLY_PROTECTED", "STOP_ONLY_PROTECTED"}:
            return _critical("protection_unverified_after_recovery",
                             f"classification={prot}")
    elif prot not in {"FULLY_PROTECTED", "STOP_ONLY_PROTECTED"}:
        # UNKNOWN (or any future classification) must never fall through.
        return _critical("unknown_protection_classification",
                         f"classification={prot}")

    # ---- Prospective telemetry (OBSERVATIONAL ONLY) ---------------------
    # Placed here deliberately: this is the ONLY terminal path where the
    # submission succeeded, durable state persisted inside the mutation lock,
    # ORDER_SUBMITTED was journalled, the parent status poll completed, and a
    # live protective stop was VERIFIED. Every emergency / unknown-state branch
    # has already returned above, so no telemetry I/O can precede or delay
    # parent reconciliation, stop protection or any broker-safety operation.
    #
    # The call is fully bounded: it returns a bool nothing branches on, cannot
    # raise, and cannot alter the return value below.
    try:
        from state import execution_telemetry as _telemetry
        _entry_fill = None
        try:
            _entry_fill = float(getattr(verify_pos, "avg_entry_price", None))
        except (TypeError, ValueError):
            _entry_fill = entry_price
        _meta = (pending.get("metadata", {}) if pending else {}) or {}
        _telemetry.safe_emit(
            _telemetry.telemetry_path(),
            _telemetry.build_entry_record(
                client_order_id=client_order_id,
                entry_order_id=parent_order_id,
                tp_order_id=tp_order_id,
                sl_order_id=sl_order_id,
                symbol=symbol,
                side=direction,
                qty=qty,
                entry_fill=_entry_fill,
                sl=sl_price,
                tp=tp_price,
                risk_per_share=(abs(entry_price - sl_price)
                                if entry_price is not None and sl_price is not None
                                else None),
                entry_timestamp=datetime.datetime.now(datetime.timezone.utc),
                signal_timestamp=(pending.get("signal_date") if pending else None),
                setup_rank=(pending.get("setup_rank") if pending else None),
                atr_at_signal=(pending.get("atr_at_signal") if pending else None),
                atr_regime=_meta.get("atr_regime"),
                data_source=_meta.get("data_source"),
                session_bucket=_meta.get("session_bucket"),
                strategy_epoch=PENDING_STRATEGY_EPOCH_ID,
                strategy_epoch_since=PENDING_STRATEGY_EPOCH_SINCE_UTC,
                strategy_epoch_config_identity=PENDING_CONFIG_IDENTITY,
            ),
        )
    except Exception as _e:                      # noqa: BLE001 - observational
        print(f"[TELEMETRY WARN] {symbol} entry telemetry skipped: "
              f"{type(_e).__name__}")

    return {
        "status": "submitted_protected",
        "protection": prot,
        "symbol": symbol,
        "direction": direction,
        "qty": qty,
        "tp": tp_price,
        "sl": sl_price,
        "client_order_id": client_order_id,
        "alpaca_order_id": parent_order_id,
        "tp_order_id": tp_order_id,
        "sl_order_id": sl_order_id,
        "order_class": "bracket",
    }
