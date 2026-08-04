"""Parity check for stock_bot_1h.py — verifies Stage 1 + Stage 2A + Stage 2B
are present in the SAVED file (not an intended patch).

Run:  python verify_project_stage.py
Exit code 0 = all checks pass, 1 = at least one failed.

It mixes two kinds of checks:
  - static  : regex/text inspection of the actual on-disk source file
  - runtime : import the module and exercise the real functions
The module imports without live Alpaca calls (the trading/data clients are
lazy), so no real credentials are needed.
"""
import os
import re
import os as _os
import tempfile as _tempfile

# P0 Phase 1: isolate runtime state (latch / locks / generation barrier) and
# establish the entry-generation barrier this verifier's entry paths require.
_STATE_DIR = _tempfile.mkdtemp(prefix="verify_stage_")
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

import sys
import csv
import inspect
import tempfile
import datetime

# Isolate any file writes (state/cache) to a temp dir, and pin env so we test
# the built-in DEFAULTS rather than whatever happens to be exported locally.
os.environ.setdefault("ALPACA_API_KEY", "dummy")
os.environ.setdefault("ALPACA_API_SECRET", "dummy")
os.environ.pop("DATA_SOURCE", None)
os.environ.pop("ALLOW_YFINANCE_EXECUTION_DATA", None)

import stock_bot_1h as b  # noqa: E402

SRC = open(inspect.getsourcefile(b), encoding="utf-8").read()

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def func_body(name):
    """Return the source text of a top-level function, or '' if not found."""
    m = re.search(rf"\ndef {name}\(.*?(?=\ndef |\Z)", SRC, re.S)
    return m.group(0) if m else ""


# 1) age-out happens before the live-readiness gate in fill_pending_paper_order
# (extracted to orchestration/entry_flow.py in Task 9; follow the re-exported
# function to its real definition rather than scanning the monolith source).
fp = inspect.getsource(b.fill_pending_paper_order)
try:
    ok1 = fp.index("rejected_pending_too_old") < fp.index("live_entries_allowed()")
except ValueError:
    ok1 = False
record("1. age-out before live-readiness gate", ok1)

# 2) flatten has NO broad bare-"qty" error matching
fl = func_body("flatten_position_for_symbol")
ok2 = (re.search(r'"qty"\s+in\s+msg', fl) is None
       and all(tok in fl for tok in ('"insufficient"', '"available"', '"held"')))
record('2. no broad "qty" in flatten error match', ok2)

# 3) flatten: cancel -> 5x settle poll -> retry close, in that order
try:
    i_cancel = fl.index("cancel_open_orders_for_symbol(symbol)")
    i_poll = fl.index("for _attempt in range(5)")
    i_retry = fl.index('_close("close_position_post_cancel")')
    ok3 = (i_cancel < i_poll < i_retry) and "get_open_orders(symbol)" in fl
except ValueError:
    ok3 = False
record("3. flatten cancel -> 5x settle poll -> retry", ok3)

# 4) _PAPER_STATE_SCHEMA exists and is a non-empty dict
schema = getattr(b, "_PAPER_STATE_SCHEMA", None)
ok4 = isinstance(schema, dict) and "pending_orders" in schema
record("4. _PAPER_STATE_SCHEMA exists", ok4,
       f"keys={len(schema) if isinstance(schema, dict) else 'n/a'}")

# 5) _STATE_TRUSTED_KEY exists
ok5 = isinstance(getattr(b, "_STATE_TRUSTED_KEY", None), str)
record("5. _STATE_TRUSTED_KEY exists", ok5, f"={getattr(b, '_STATE_TRUSTED_KEY', None)!r}")

# 6) save_paper_trade_state uses fsync + os.replace
# (extracted to state/paper_state.py in Stage 4; follow the re-exported
# function to its real definition rather than scanning the monolith source).
sv = inspect.getsource(b.save_paper_trade_state)
ok6 = "os.fsync" in sv and "os.replace(tmp" in sv
record("6. save uses fsync + os.replace", ok6)

# 7) unreadable/untrusted state blocks entries via state_untrusted_block (runtime)
os.chdir(tempfile.mkdtemp())
st = b._default_paper_state()
st[b._STATE_TRUSTED_KEY] = False  # simulate the unreadable-file degraded load
st["pending_orders"]["AMZN"] = {
    "direction": "BUY", "signal_date": "2026-06-03T14:00:00+00:00",
    "atr_at_signal": 1.0, "modeled_entry": 100.0, "setup_rank": "A",
}
res = b.fill_pending_paper_order(st, "AMZN", {"date": "2026-06-03T15:00:00+00:00", "open": 100.0})
ok7 = isinstance(res, dict) and res.get("status") == "state_untrusted_block"
record("7. untrusted state -> state_untrusted_block", ok7, f"got={res}")

# 8) DATA_SOURCE default is alpaca (env unset above)
ok8 = getattr(b, "DATA_SOURCE", None) == "alpaca"
record("8. DATA_SOURCE default is alpaca", ok8, f"={getattr(b, 'DATA_SOURCE', None)!r}")

# 9) ALLOW_YFINANCE_EXECUTION_DATA exists and defaults False
flag = getattr(b, "ALLOW_YFINANCE_EXECUTION_DATA", "MISSING")
ok9 = flag is False
record("9. ALLOW_YFINANCE_EXECUTION_DATA defaults False", ok9, f"={flag!r}")

# 10) data_is_entry_safe blocks a non-alpaca source unless override is true (runtime)
b._DATA_HEALTH.clear()
b._record_data_health("AMZN", fresh=True, reason="fetched", source="yfinance")
b.ALLOW_YFINANCE_EXECUTION_DATA = False
blocked = b.data_is_entry_safe("AMZN")[0] is False
b.ALLOW_YFINANCE_EXECUTION_DATA = True
allowed = b.data_is_entry_safe("AMZN")[0] is True
b.ALLOW_YFINANCE_EXECUTION_DATA = False
b._record_data_health("AMZN", fresh=True, reason="fetched", source="alpaca")
alpaca_ok = b.data_is_entry_safe("AMZN")[0] is True
ok10 = blocked and allowed and alpaca_ok
record("10. data_is_entry_safe blocks non-alpaca unless override", ok10,
       f"yf_blocked={blocked} yf_override={allowed} alpaca_ok={alpaca_ok}")

# 11) per-source cache separation
yf_file = b._cache_file("AMZN", "yfinance")
al_file = b._cache_file("AMZN", "alpaca")
ok11 = yf_file != al_file and "alpaca" in al_file
record("11. per-source cache separation", ok11, f"{yf_file} | {al_file}")

# 12) backtest call sites pin source="yfinance"
n_bt = SRC.count('fetch_candles(symbol, source="yfinance")')
ok12 = n_bt >= 3
record("12. backtest calls source='yfinance'", ok12, f"count={n_bt}")

# ---- Stage 3A: live_readiness.json writer --------------------------------

# 13) analysis/live_readiness.py exists and defines the two entry points
lr = None
try:
    from analysis import live_readiness as lr  # noqa: E402
    ok13 = callable(getattr(lr, "compute_readiness", None)) and \
        callable(getattr(lr, "write_live_readiness", None))
except Exception as e:  # import failure is itself a failed check
    ok13 = False
    record("13. live_readiness.py defines compute/write", False, f"import error: {e}")
else:
    record("13. live_readiness.py defines compute/write", ok13)

# 14) writer uses atomic tmp + fsync + os.replace (static + runtime no-residue)
if lr is not None:
    wsrc = inspect.getsource(lr.write_live_readiness)
    static_ok = ("tempfile" in wsrc or ".tmp" in wsrc) and "os.fsync" in wsrc and "os.replace(" in wsrc
    # runtime: write a real file from a temp dataset, confirm no .tmp residue
    rt_dir = tempfile.mkdtemp()
    out_path = os.path.join(rt_dir, "reports", "live_readiness.json")

    class _T:  # minimal Trade-like stub: only the fields the writer reads
        def __init__(self, r, pnl, closed):
            self._r, self.realized_pnl = r, pnl
            self.closed_dt = closed
        @property
        def r_multiple(self):
            return self._r

    base_dt = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
    sample = [_T(2.0, 10.0, base_dt), _T(-1.0, -5.0, base_dt + datetime.timedelta(hours=1))]
    lr.write_live_readiness(sample, out_path, source_report="reports/x.json")
    residue = [f for f in os.listdir(os.path.dirname(out_path)) if f.startswith(".live_readiness_")]
    runtime_ok = os.path.exists(out_path) and residue == []
    record("14. readiness writer atomic (tmp+fsync+os.replace)", static_ok and runtime_ok,
           f"static={static_ok} no_residue={residue == []}")
else:
    record("14. readiness writer atomic (tmp+fsync+os.replace)", False, "module missing")

# 15) evaluate_live_readiness fails closed on missing/invalid/stale generated_at_utc
now = datetime.datetime(2026, 6, 3, 12, 0, tzinfo=datetime.timezone.utc)
max_age = getattr(b, "LIVE_READINESS_MAX_AGE_HOURS", None)

def _good(**kw):
    # A fully-acceptable readiness dict; override one key to test one failure.
    # Updated for the config-SSOT/strict-gate contract: the readiness payload
    # now also carries profit_factor, max_consecutive_losses, and per-symbol /
    # per-setup-rank bundles that the strict extended gate evaluates. This
    # fixture supplies compliant values so the test still isolates the
    # generated_at_utc (staleness) behavior it is asserting.
    _sym_ok = {"trades": 60, "expectancy_r": 0.20, "profit_factor": 1.6,
               "win_rate": 0.55, "max_drawdown_pct": 4.0, "max_consecutive_losses": 3}
    _trade_syms = b._cfg("symbols", "trade_symbols", []) or \
        ["AAPL", "MSFT", "AMZN", "META", "NVDA", "TSLA"]
    d = {"trades": 120, "r_eligible_trades": 120, "expectancy_r": 0.20,
         "max_drawdown_pct": 3.0, "scope": "full_history",
         "profit_factor": 1.6, "win_rate": 0.55, "max_consecutive_losses": 3,
         "per_symbol": {s: dict(_sym_ok) for s in _trade_syms},
         "per_rank": {"A": {"trades": 60, "expectancy_r": 0.20, "profit_factor": 1.6}},
         "generated_at_utc": now.isoformat()}
    d.update(kw)
    return d

fresh_ok = b.evaluate_live_readiness(_good(), now=now)[0] is True
missing_blocks = b.evaluate_live_readiness(
    {k: v for k, v in _good().items() if k != "generated_at_utc"}, now=now)[0] is False
invalid_blocks = b.evaluate_live_readiness(_good(generated_at_utc="not-a-date"), now=now)[0] is False
stale_gen = (now - datetime.timedelta(hours=(max_age or 48) + 1)).isoformat()
stale_blocks = b.evaluate_live_readiness(_good(generated_at_utc=stale_gen), now=now)[0] is False
ok15 = (isinstance(max_age, (int, float)) and fresh_ok
        and missing_blocks and invalid_blocks and stale_blocks)
record("15. gate fails closed on missing/invalid/stale generated_at_utc", ok15,
       f"max_age={max_age}h fresh_ok={fresh_ok} missing={missing_blocks} "
       f"invalid={invalid_blocks} stale={stale_blocks}")

# ---- Stage 3A runtime metric checks --------------------------------------
if lr is not None:
    # Build a temp closed_trades.csv and load it through the REAL loader so the
    # r_multiple computation is exercised exactly as in production.
    from analysis.trade_loader import load_trades  # noqa: E402
    ds_dir = tempfile.mkdtemp()
    csv_path = os.path.join(ds_dir, "closed_trades.csv")
    header = ["opened_at", "closed_at", "symbol", "direction", "setup_rank", "qty",
              "entry_price", "exit_price", "sl_price", "tp_price", "exit_reason",
              "realized_pnl", "atr_at_signal", "hour_of_day", "client_order_id"]
    # Two BUYs, risk_per_unit=5, qty=1 -> risk=$5 each.
    #   pnl=+10 -> R=+2.0 ; pnl=-5 -> R=-1.0 ; mean R = +0.5 (mean $ = +2.5)
    rows = [
        ["2026-06-01T14:30:00+00:00", "2026-06-01T15:30:00+00:00", "AMZN", "BUY", "A",
         "1", "100", "110", "95", "120", "take_profit", "10", "1.0", "14", "o1"],
        ["2026-06-01T16:30:00+00:00", "2026-06-01T17:30:00+00:00", "AMZN", "BUY", "A",
         "1", "100", "95", "95", "120", "stop_loss", "-5", "1.0", "16", "o2"],
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    tr = load_trades(csv_path)

    # expectancy_r is R-based (0.5), NOT mean dollars (2.5)
    pay = lr.compute_readiness(tr, now=now)
    exp_r_ok = abs(pay["expectancy_r"] - 0.5) < 1e-6 and abs(pay["expectancy_r"] - 2.5) > 1e-6
    closed_only_ok = pay["trades"] == 2  # only rows in closed_trades.csv
    record("R1. expectancy_r is R-based (0.5), not dollars (2.5)", exp_r_ok,
           f"expectancy_r={pay['expectancy_r']}")

    # max_drawdown_pct varies with start_equity (proves percent, not dollars)
    dd_small = lr.max_drawdown_pct([-1000.0], 10000.0)
    dd_big = lr.max_drawdown_pct([-1000.0], 100000.0)
    dd_pct_ok = abs(dd_small - 10.0) < 1e-9 and abs(dd_big - 1.0) < 1e-9 and dd_small != dd_big
    record("R2. max_drawdown_pct is percent & varies with start_equity", dd_pct_ok,
           f"10k->{dd_small}% 100k->{dd_big}%")

    record("R3. readiness from closed trades only (count==rows)", closed_only_ok,
           f"trades={pay['trades']}")

    # stale report blocks (end-to-end through the gate)
    stale_pay = lr.compute_readiness(
        tr, now=now - datetime.timedelta(hours=(max_age or 48) + 5))
    record("R4. stale readiness payload blocks via gate",
           b.evaluate_live_readiness(stale_pay, now=now)[0] is False)

# ---- Stage 3A hardening: scope + R-coverage ------------------------------

# 16) a scoped run (--rank) must NOT write canonical live_readiness.json;
#     a full run must. Integration test via run_analysis.main().
try:
    import run_analysis as ra  # noqa: E402
    work = tempfile.mkdtemp()
    closed = os.path.join(work, "closed_trades.csv")
    hdr = ["opened_at", "closed_at", "symbol", "direction", "setup_rank", "qty",
           "entry_price", "exit_price", "sl_price", "tp_price", "exit_reason",
           "realized_pnl", "atr_at_signal", "hour_of_day", "client_order_id"]
    rrows = [
        ["2026-06-01T14:30:00+00:00", "2026-06-01T15:30:00+00:00", "AMZN", "BUY", "A",
         "1", "100", "110", "95", "120", "take_profit", "10", "1.0", "14", "o1"],
        ["2026-06-01T16:30:00+00:00", "2026-06-01T17:30:00+00:00", "AMZN", "BUY", "A",
         "1", "100", "95", "95", "120", "stop_loss", "-5", "1.0", "16", "o2"],
    ]
    with open(closed, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(hdr)
        w.writerows(rrows)
    rep = os.path.join(work, "reports")
    canonical = os.path.join(rep, "live_readiness.json")

    # scoped run
    ra.main(["--closed", closed, "--reports-dir", rep, "--rank", "A"])
    canonical_absent = not os.path.exists(canonical)
    scoped_made = os.path.isdir(rep) and any(
        fn.startswith("live_readiness_scoped") for fn in os.listdir(rep))
    # full run
    ra.main(["--closed", closed, "--reports-dir", rep])
    canonical_present = os.path.exists(canonical)
    ok16 = canonical_absent and scoped_made and canonical_present
    record("16. scoped run cannot overwrite canonical readiness", ok16,
           f"scoped_absent={canonical_absent} scoped_sidecar={scoped_made} "
           f"full_writes_canonical={canonical_present}")
except Exception as e:
    record("16. scoped run cannot overwrite canonical readiness", False,
           f"error: {type(e).__name__}:{e}")

# 17) non-full-history scope is rejected by the gate
scope_scoped_blocks = b.evaluate_live_readiness(_good(scope="scoped"), now=now)[0] is False
scope_missing_blocks = b.evaluate_live_readiness(
    {k: v for k, v in _good().items() if k != "scope"}, now=now)[0] is False
record("17. non-full-history / missing scope rejected", scope_scoped_blocks and scope_missing_blocks,
       f"scoped_blocked={scope_scoped_blocks} missing_blocked={scope_missing_blocks}")

# 18) incomplete R coverage is rejected
incomplete_blocks = b.evaluate_live_readiness(
    _good(trades=50, r_eligible_trades=30), now=now)
ok18 = incomplete_blocks[0] is False and any("incomplete_r_coverage" in r for r in incomplete_blocks[1])
record("18. incomplete R coverage rejected", ok18, f"reasons={incomplete_blocks[1]}")

# 18b) a real dataset with a missing-SL trade -> r_eligible < trades -> blocked
if lr is not None:
    bad_rows = list(rrows) + [
        ["2026-06-02T14:30:00+00:00", "2026-06-02T15:30:00+00:00", "AMZN", "BUY", "A",
         "1", "100", "105", "", "120", "manual", "5", "1.0", "14", "o3"],  # no SL -> R None
    ]
    bad_csv = os.path.join(tempfile.mkdtemp(), "closed_trades.csv")
    with open(bad_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(hdr)
        w.writerows(bad_rows)
    from analysis.trade_loader import load_trades as _lt  # noqa: E402
    bad_tr = _lt(bad_csv)
    bad_pay = lr.compute_readiness(bad_tr, now=now)
    ok18b = (bad_pay["trades"] == 3 and bad_pay["r_eligible_trades"] == 2
             and b.evaluate_live_readiness(bad_pay, now=now)[0] is False)
    record("18b. missing-SL trade -> r_eligible<trades -> blocked", ok18b,
           f"trades={bad_pay['trades']} r_eligible={bad_pay['r_eligible_trades']}")

# 19) complete valid R coverage + thresholds + full scope + fresh -> accepted
ok19 = b.evaluate_live_readiness(_good(), now=now)[0] is True
record("19. complete coverage + thresholds + full scope -> accepted", ok19)


# ---- report ---------------------------------------------------------------
print("\n=== stock_bot_1h.py parity check (Stage 1 + 2A + 2B + 3A + 3A-hardening) ===")
print(f"source file: {inspect.getsourcefile(b)}\n")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    tag = "PASS" if ok else "FAIL"
    line = f"[{tag}] {name}"
    if detail:
        line += f"   ({detail})"
    print(line)

print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
