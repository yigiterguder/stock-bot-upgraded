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
       print(
        f"[PENDING CANCEL] {symbol} too old: "
        f"age={pending_age_hours:.1f}h limit={MAX_PENDING_AGE_HOURS}h"
    )
       del state["pending_orders"][symbol]
       return {"status": "rejected_pending_too_old"}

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
    client_order_id = (
        f"{STRATEGY_VERSION}_{symbol}_{direction}_"
        f"sig{sig_token}_bar{bar_token}"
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

    try:
        order = submit_alpaca_bracket_order(
            symbol=symbol,
            side=direction,
            qty=qty,
            tp_price=tp_price,
            sl_price=sl_price,
            client_order_id=client_order_id,
        )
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
    try:
        verify_pos = None
        verify_orders = []
        prot = "UNKNOWN"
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
        if verify_pos is not None:
            print(f"[BRACKET PROTECTION VERIFY] {symbol} classification={prot}")
            if prot in {"UNPROTECTED", "UNDERPROTECTED"}:
                print(
                    f"[BRACKET PROTECTION VERIFY] {symbol} {prot} after fill; "
                    f"running recovery (attach stop or flatten)"
                )
                check_and_protect(symbol, verify_pos, verify_orders, set())
    except Exception as e:
        print(f"[BRACKET PROTECTION VERIFY ERROR] {symbol}: {type(e).__name__}:{e}")

    return {
        "status": "submitted",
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
