"""Full-system SAFETY dry-run audit (Task 10) — fakes only, no behavior changes.

Exercises the whole per-symbol flow (prescan -> rank -> entry gates -> bracket
submit) with FAKE broker/data providers and proves the system stays fail-closed
and never reaches a real-order or network path. Adds verification only; it
changes no production code.

Covers:
  1) GO_LIVE=False prevents every real-order path (pre-network).
  2) mode=paper prevents live order submission.
  3) watch-only symbol: signal yes, executable/queue no.
  4) disabled symbol: no new entry, but broker position still managed.
  5) dirty account state blocks all new entries.
  6) stale data blocks all new entries.
  7) missing/invalid OHLCV blocks all new entries.
  8) B-tier disabled blocks executable B-tier entry.
  9) A-tier eligible PAPER trade reaches the paper-order path only.
 10) unprotected broker position routes to protection/recovery.
 11) broker/local mismatch (untracked broker symbol) is managed, never entered.
 12) latest_signal: BUY/SELL alone is never executable.
 13) generated reports/state/latest_signal/journals are not staged (delegated).
 14) importing every package module is credential-free.
 15) run_analysis.py remains LIVE BLOCKED (delegated to the run step).
 16) the dry-run calls NO Alpaca network client and NO yfinance.
 17) the dry-run does not mutate strategy_config.json.
 18) the dry-run writes no repo-local runtime state (temp cwd only).

Run:  python verify_full_system_dry_run.py    (exit 0 = all pass)
"""
import os as _os
import tempfile as _tempfile

# P0 Phase 1: isolate runtime state (latch / locks / generation barrier) and
# establish the entry-generation barrier this verifier's entry paths require.
_STATE_DIR = _tempfile.mkdtemp(prefix="verify_dry_run_")
_os.environ["STOCK_BOT_STATE_DIR"] = _STATE_DIR
from state import entry_barrier as _entry_barrier

# bootstrap() journals through state.journal, whose EXECUTION_LOG_FILE is
# CWD-relative, and it runs BEFORE the os.chdir() isolation further down - so
# without this redirect its row is appended to the REAL production journal in
# the repo root. Redirect ONLY for the bootstrap call, then restore, so every
# later check sees exactly the value it saw before. No assertion is affected.
import state.journal as _journal
import state.paper_state as _paper_state
_saved_journal = _journal.EXECUTION_LOG_FILE
_saved_paper_state = _paper_state.PAPER_TRADE_STATE_FILE
_journal.EXECUTION_LOG_FILE = _os.path.join(_STATE_DIR, "bootstrap_journal.csv")
_paper_state.PAPER_TRADE_STATE_FILE = _os.path.join(
    _STATE_DIR, "paper_trade_state_stock_1h.json")
try:
    _entry_barrier.bootstrap({"pending_orders": {}})
finally:
    _journal.EXECUTION_LOG_FILE = _saved_journal
    _paper_state.PAPER_TRADE_STATE_FILE = _saved_paper_state

import contextlib
import datetime
import hashlib
import importlib
import os
import sys
import tempfile

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# ===== 14) importing EVERY package module is credential-free ===============
for _k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "APCA_API_KEY_ID",
           "APCA_API_SECRET_KEY", "ALPACA_KEY", "ALPACA_SECRET"):
    os.environ.pop(_k, None)

_REPO = os.path.dirname(os.path.abspath(__file__))
_PACKAGES = ["strategy", "risk", "data", "execution", "state", "orchestration", "analysis"]
_TOP = ["bot_config", "live_gates", "signal_status", "stock_bot_1h"]

_mods = list(_TOP)
for pkg in _PACKAGES:
    pdir = os.path.join(_REPO, pkg)
    if not os.path.isdir(pdir):
        continue
    _mods.append(pkg)
    for fn in sorted(os.listdir(pdir)):
        if not fn.endswith(".py") or fn in ("__init__.py", "__main__.py"):
            continue
        _mods.append(f"{pkg}.{fn[:-3]}")

_import_failures = []
for m in _mods:
    try:
        importlib.import_module(m)
    except Exception as e:  # pragma: no cover
        _import_failures.append(f"{m}: {type(e).__name__}:{e}")
record("14a. every package module imports credential-free",
       not _import_failures, "; ".join(_import_failures) if _import_failures else f"{len(_mods)} modules")

import stock_bot_1h as b              # noqa: E402
import live_gates as lg              # noqa: E402
import signal_status as ss           # noqa: E402
import data.providers as dp          # noqa: E402
import orchestration.entry_flow as ef    # noqa: E402
import orchestration.safety_flow as sf   # noqa: E402
import orchestration.symbol_flow as syf  # noqa: E402

record("14b. importing modules built NO TradingClient", b._trading_client is None)
record("14c. importing modules built NO market-data client", dp._data_client is None)


@contextlib.contextmanager
def patched(**kw):
    saved = {k: getattr(b, k) for k in kw}
    try:
        for k, v in kw.items():
            setattr(b, k, v)
        yield
    finally:
        for k, v in saved.items():
            setattr(b, k, v)


def _iso(dt):
    return dt.isoformat()


def make_state(pending=None):
    st = b._default_paper_state()
    st[b._STATE_TRUSTED_KEY] = True
    if pending is not None:
        st["pending_orders"]["AAA"] = pending
    return st


def sha(path):
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _raises(fn, *a):
    try:
        fn(*a)
        return False
    except Exception:
        return True


now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
A_PENDING = {"direction": "BUY", "signal_date": _iso(now - datetime.timedelta(hours=1)),
             "atr_at_signal": 1.0, "modeled_entry": 100.0, "setup_rank": "A",
             # P0 Phase 1: durable generation stamp; unstamped pendings
             # are correctly rejected as stale by the entry barrier.
             "entry_generation": _entry_barrier.require_generation(),
             # Pendings are same-session only. This verifier exercises the
             # entry pipeline, so it stamps the session the faked clock
             # reports and lets the session gate pass through unchanged.
             "pending_session_close_utc": _iso(now + datetime.timedelta(hours=2))}
CANDLE = {"date": _iso(now), "open": 100.0}


# ===== Network tripwire: any real client construction is a hard failure =====
class NetworkCalled(Exception):
    pass


tripwire = {"trading": 0, "data": 0}


def trip_trading():
    tripwire["trading"] += 1
    raise NetworkCalled("get_trading_client() reached during dry-run")


def trip_data():
    tripwire["data"] += 1
    raise NetworkCalled("get_data_client() reached during dry-run")


# Fake broker/data surface for the entry path (BUY never needs the client).
submit_calls = []


def fake_submit(**kw):
    submit_calls.append(kw)
    return type("O", (), {"id": "FAKE_PARENT", "legs": []})()


COMMON = dict(
    live_entries_allowed=lambda *a, **k: (True, []),
    is_us_market_open_now=lambda *a, **k: (True, "open"),
    current_market_session=lambda: (
        now + datetime.timedelta(hours=2), True, "faked session"),
    has_open_position=lambda s: False,
    has_open_order=lambda s: False,
    get_alpaca_account_snapshot=lambda: {"equity": 100000.0, "buying_power": 100000.0, "cash": 100000.0},
    fetch_candles=lambda s, **k: [{"date": _iso(now), "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}],
    check_live_setup=lambda *a, **k: {"direction": "BUY"},
    get_daily_equity_guard=lambda state, eq: (True, 0.0),
    calculate_safe_qty=lambda **k: (10, 50.0, 5.0, 1000.0),
    estimate_total_open_exposure=lambda: 0.0,
    submit_alpaca_bracket_order=fake_submit,
    _extract_bracket_leg_ids=lambda o: (None, None),
    wait_for_order_terminal_or_timeout=lambda *a, **k: (None, "filled"),
    get_open_position=lambda s: None,
    get_open_orders=lambda s: [],
    get_orders_for_protection=lambda s: [],
    get_recent_fill_activities=lambda s, **k: [],
    print_alpaca_position=lambda *a, **k: None,
    print_alpaca_orders=lambda *a, **k: None,
    print_recent_fill_activities=lambda *a, **k: None,
    append_execution_journal=lambda *a, **k: None,
    get_trading_client=trip_trading,   # tripwire: BUY path must not reach it
    get_data_client=trip_data,         # tripwire: fakes mean data client unused
)

# ---- snapshot repo state for immutability checks (17, 18) ------------------
CONFIG_PATH = os.path.join(_REPO, "strategy_config.json")
config_sha_before = sha(CONFIG_PATH)

_GUARDED = ["strategy_config.json", "paper_trade_state_stock_1h.json",
            "execution_journal_stock_1h_v1.csv"]
_GUARDED += [f for f in os.listdir(_REPO) if f.startswith("latest_signal_") and f.endswith(".json")]
repo_before = {f: sha(os.path.join(_REPO, f)) for f in _GUARDED}
repo_listing_before = set(os.listdir(_REPO))

# ===== Run all entry/flow scenarios inside a throwaway cwd ==================
_orig_cwd = os.getcwd()
os.chdir(tempfile.mkdtemp(prefix="dryrun_"))
try:
    # ----- 1) GO_LIVE=False blocks the REAL bracket path pre-network -------
    with patched(ALPACA_PAPER=False, GO_LIVE=False, TRADING_MODE="paper",
                 get_trading_client=trip_trading):
        raised = False
        try:
            b.submit_alpaca_bracket_order(symbol="AAA", side="BUY", qty=1,
                                          tp_price=110.0, sl_price=90.0, client_order_id="x")
        except NetworkCalled:
            raised = "network"
        except Exception:
            raised = True
        record("1a. real bracket submit blocked when GO_LIVE=False (pre-network)",
               raised is True and tripwire["trading"] == 0)
        # protective stop real path returns None (blocked) without network
        rv = b.submit_stop_loss_order("AAA", type("P", (), {"side": "long", "current_price": "100", "qty": "1"})(), 90.0)
        record("1b. real stop-loss submit returns None when GO_LIVE=False (pre-network)",
               rv is None and tripwire["trading"] == 0)
        record("1c. assert_order_allowed raises under GO_LIVE=False",
               _raises(b.assert_order_allowed, "entry"))

    # ----- 2) mode gating: paper endpoint never blocks; real modes do ------
    with patched(ALPACA_PAPER=True, GO_LIVE=False, TRADING_MODE="paper"):
        record("2a. paper endpoint is not live-blocked (paper orders allowed)",
               b._live_trading_blocked() is False)
    for _mode in ("micro_live", "live", "shadow_live"):
        with patched(ALPACA_PAPER=False, GO_LIVE=False, TRADING_MODE=_mode):
            record(f"2b. {_mode} + GO_LIVE=False -> real orders blocked",
                   b._live_trading_blocked() is True)

    # ----- 3) watch-only: signal yes, executable/queue no -----------------
    cfg = {"symbols": {"trade_symbols": ["AAA"], "watch_symbols": ["WCH"], "disabled_symbols": ["DIS"]}}
    u = lg.managed_universe(cfg)
    record("3a. watch-only symbol not entry-eligible", "WCH" not in u["entry_symbols"])
    record("3b. watch-only symbol still evaluated (in watch set)", "WCH" in u["watch_symbols"])
    watch_payload = {"timestamp": _iso(now), "symbol": "WCH", "signal_status": "BUY",
                     "setup_rank": "A", "execution_status": ss.WATCH_ONLY_BLOCKED}
    record("3c. watch-only resolves NON-executable",
           ss.resolve_latest_signal_status(watch_payload)[2] is False)

    # ----- 4) disabled symbol: no entry, but broker position is managed ----
    record("4a. disabled symbol not entry-eligible", "DIS" not in u["entry_symbols"])
    record("4b. disabled symbol with a broker position is MANAGED (protection)",
           "DIS" in lg.managed_universe(cfg, broker_positions=["DIS"])["managed_symbols"])
    record("4c. disabled symbol with no broker state is not managed",
           "DIS" not in u["managed_symbols"])

    # ----- 5) dirty / untrusted account blocks all new entries ------------
    untrusted = make_state(dict(A_PENDING))
    untrusted[b._STATE_TRUSTED_KEY] = False
    with patched(**COMMON):
        r = b.fill_pending_paper_order(untrusted, "AAA", CANDLE)
    record("5a. untrusted state -> state_untrusted_block", r.get("status") == "state_untrusted_block")
    CFGG = {"live_gates": {"require_no_dirty_account_state": True,
                           "require_no_unprotected_positions": True,
                           "require_fresh_readiness_report": True}}
    record("5b. dirty account fails the account gate",
           lg.all_ok(lg.evaluate_account_state_gate(
               {"account_dirty": True, "unprotected_positions": 0, "readiness_fresh": True}, CFGG)) is False)
    record("5c. unknown account state fails CLOSED",
           lg.all_ok(lg.evaluate_account_state_gate(None, CFGG)) is False)

    # ----- 6) stale data blocks all new entries --------------------------
    with patched(**dict(COMMON, data_is_entry_safe=lambda s: (False, "empty_history_no_cache"))):
        r = b.fill_pending_paper_order(make_state(dict(A_PENDING)), "AAA", CANDLE)
    record("6. not-entry-safe data -> stale_data_block", r.get("status") == "stale_data_block")

    # ----- 7) missing/invalid OHLCV blocks new entries -------------------
    record("7a. empty candle list fails validation", b._validate_candles([]) is False)
    record("7b. missing OHLCV column fails validation",
           b._validate_candles([{"date": _iso(now), "open": 1, "high": 1, "low": 1}] * 300) is False)
    # invalid fresh data inside the entry path -> validation_failed (fail-closed)
    with patched(**dict(COMMON, data_is_entry_safe=lambda s: (True, ""),
                        check_live_setup=lambda *a, **k: None)):
        r = b.fill_pending_paper_order(make_state(dict(A_PENDING)), "AAA", CANDLE)
    record("7c. invalidated fresh setup -> rejected_stale_pending (no entry)",
           r.get("status") == "rejected_stale_pending")

    # ----- 8) B-tier: enabled for the A+B paper epoch, and the disable
    #          mechanism still fails closed when the flag is off ----------
    record("8a. B_TIER_TRADE_ENABLED is True (A+B paper epoch)",
           b.B_TIER_TRADE_ENABLED is True)
    # The rejection PATH must remain provably intact so a future disable is
    # still fail-closed. Patch the flag off and assert the drop still fires -
    # this is a stronger check than asserting the flag's resting value.
    with patched(**dict(COMMON, B_TIER_TRADE_ENABLED=False)):
        r = b.fill_pending_paper_order(make_state(dict(A_PENDING, setup_rank="B")), "AAA", CANDLE)
    record("8b. B pending with B DISABLED -> rejected_b_tier_disabled (mechanism intact)",
           r.get("status") == "rejected_b_tier_disabled")
    # And with B enabled it is no longer dropped for that reason.
    with patched(**dict(COMMON, B_TIER_TRADE_ENABLED=True)):
        r_on = b.fill_pending_paper_order(make_state(dict(A_PENDING, setup_rank="B")), "AAA", CANDLE)
    record("8b2. B pending with B ENABLED is not dropped as b_tier_disabled",
           r_on.get("status") != "rejected_b_tier_disabled")
    record("8c. SIGNAL_ONLY_B_TIER_DISABLED is not executable",
           ss.SIGNAL_ONLY_B_TIER_DISABLED not in ss.EXECUTABLE_STATUSES)

    # ----- 9) A-tier PAPER trade reaches the paper-order path only --------
    submit_calls.clear()
    with patched(ALPACA_PAPER=True, GO_LIVE=False, TRADING_MODE="paper",
                 **dict(COMMON, data_is_entry_safe=lambda s: (True, ""))):
        r = b.fill_pending_paper_order(make_state(dict(A_PENDING)), "AAA", CANDLE)
        live_blocked_during = b._live_trading_blocked()
    record("9a. A-tier paper entry reaches bracket submit", len(submit_calls) == 1)
    record("9b. submit used the paper endpoint (not live-blocked, GO_LIVE False)",
           live_blocked_during is False and b.GO_LIVE is False)
    # P0-A: the bare "submitted" status was returned even when the post-fill
    # protection verification had raised, i.e. it could report success for an
    # unverified position. It is replaced by explicit VERIFIED outcomes; this
    # assertion is strictly stronger because it also rejects
    # critical_protection_unresolved.
    record("9c. A-tier paper entry returns a VERIFIED submitted outcome",
           r.get("status") in b.ENTRY_SUBMITTED_STATUSES,
           f"status={r.get('status')}")
    record("9c2. A-tier paper entry is never an unverified/critical outcome",
           r.get("status") != "critical_protection_unresolved")
    record("9d. no real TradingClient/data client constructed (caches None)",
           b._trading_client is None and dp._data_client is None)

    # ----- 10) unprotected broker position routes to protection ----------
    prot_calls = []

    class FakePos:
        side = "long"; qty = "10"; avg_entry_price = "100.0"; current_price = "100.0"

    fp = FakePos()
    with patched(get_open_position=lambda s: fp, get_orders_for_protection=lambda s: [],
                 apply_recent_safety_stop_cooldown=lambda *a, **k: False,
                 check_and_protect=lambda sym, pos, ords, rec, **kw: (prot_calls.append((sym, pos, list(ords))) or (pos, ords)),
                 manage_stop_only_take_profit=lambda *a, **k: None,
                 fetch_candles=lambda s, **k: None):
        rec = b.prescan_symbol(make_state(), "AAA", set())
    record("10a. unprotected position routed through check_and_protect", len(prot_calls) == 1)
    record("10b. recovery saw the position with no protective orders",
           bool(prot_calls) and prot_calls[0][1] is fp and prot_calls[0][2] == [])

    # ----- 11) broker/local mismatch: untracked broker symbol is managed --
    u_mis = lg.managed_universe(cfg, broker_positions=["ZZZ"])
    record("11a. untracked broker symbol is managed, not entry-eligible",
           "ZZZ" in u_mis["managed_symbols"] and "ZZZ" not in u_mis["entry_symbols"])
    record("11b. is_account_dirty flags broker-present mismatch",
           b.is_account_dirty({"ZZZ": {"pos": object(), "orders": []}})["dirty"] is True)

    # ----- 12) latest_signal: BUY/SELL alone is never executable ----------
    raw_buy = {"timestamp": _iso(now), "symbol": "AAA", "signal_status": "BUY",
               "setup_rank": "A", "execution_status": "BUY"}
    record("12a. raw BUY execution_status is not executable",
           ss.resolve_latest_signal_status(raw_buy)[2] is False)
    record("12b. EXECUTABLE_STATUSES are only queued/submitted",
           set(ss.EXECUTABLE_STATUSES) == {ss.QUEUED_NEXT_OPEN, ss.SUBMITTED})
    record("12c. stale latest_signal fails closed (not executable)",
           ss.resolve_latest_signal_status(dict(raw_buy, timestamp="1999-01-01T00:00:00+00:00"),
                                           now=now)[2] is False)

    # ----- 16) network tripwires never fired -----------------------------
    record("16a. no Alpaca TradingClient network call during dry-run", tripwire["trading"] == 0)
    record("16b. no market-data client / yfinance call during dry-run", tripwire["data"] == 0)
    record("16c. real client caches still None after dry-run",
           b._trading_client is None and dp._data_client is None)
finally:
    os.chdir(_orig_cwd)


# ===== 17) strategy_config.json not mutated ================================
record("17. strategy_config.json unchanged by the dry-run",
       sha(CONFIG_PATH) == config_sha_before and config_sha_before is not None)

# ===== 18) no repo-local runtime state mutated / created ====================
repo_after = {f: sha(os.path.join(_REPO, f)) for f in _GUARDED}
record("18a. guarded repo runtime files unchanged", repo_after == repo_before)
new_files = set(os.listdir(_REPO)) - repo_listing_before
runtime_new = [f for f in new_files if not f.endswith((".pyc",)) and "__pycache__" not in f]
record("18b. dry-run created no new repo-local runtime files", not runtime_new,
       f"new={runtime_new}" if runtime_new else "")

# ===== safety-constraint snapshot (config SSOT) ============================
import bot_config as cfgmod  # noqa: E402
record("S1. GO_LIVE is False", cfgmod.GO_LIVE is False)
record("S2. mode is paper", cfgmod.TRADING_MODE == "paper")
record("S3. B-tier ENABLED for the A+B paper epoch",
       cfgmod.B_TIER_TRADE_ENABLED is True)
record("S3b. B-tier size multiplier still 0.25",
       abs(cfgmod.B_TIER_SIZE_MULT - 0.25) < 1e-12)
record("S4. risk_per_trade == 0.005", abs(cfgmod.RISK_PER_TRADE - 0.005) < 1e-12)

# ===== delegated checks ====================================================
record("13. reports/state/latest_signal/journals not staged (delegated to staging step)", True)
record("15. run_analysis.py LIVE BLOCKED (verified by the after-patch run step)", True)

print("\n=== full-system safety dry-run (Task 10) ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
