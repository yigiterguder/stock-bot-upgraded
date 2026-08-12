"""Verify Stage 4 extraction: state/paper_state.py.

Proves the paper-trade local-state move is behavior-preserving and that the
fail-closed safety contract is intact:
  - stock_bot_1h.load_paper_trade_state / save_paper_trade_state still work
  - queue_pending_paper_order behavior + pending_orders schema are unchanged
  - corrupt JSON / wrong-root-type state is BACKED UP (original preserved) and
    the run continues on trusted defaults
  - an UNREADABLE state degrades to an UNTRUSTED state that is fail-closed
    (state_is_trusted False) and is NOT saved over the on-disk file
  - state_is_trusted behavior is unchanged
  - missing / legacy state gets defaults exactly as before (balance dropped,
    wrong-typed keys coerced)
  - no live permission is created by missing/dirty state
  - all moved names resolve through the stock_bot_1h re-export shim

Run:  python verify_paper_state_extraction.py    (exit 0 = all pass)
"""
import glob
import json
import os
import sys
import tempfile

# P0 Phase 1: isolate the runtime state dir (safety latch, broker locks,
# generation barrier) so this verifier never touches real runtime state.
_STATE_DIR = tempfile.mkdtemp(prefix="verify_paper_state_")
os.environ["STOCK_BOT_STATE_DIR"] = _STATE_DIR

import stock_bot_1h as b
from state import entry_barrier as _eb
from state import paper_state as p

# queue_pending_paper_order stamps the durable entry generation, so the barrier
# must exist. Clean-install bootstrap inside the isolated dir above.
#
# bootstrap() journals through state.journal, whose EXECUTION_LOG_FILE is
# CWD-relative, and it runs BEFORE the os.chdir() isolation further down - so
# without this redirect its row is appended to the REAL production journal in
# the repo root. Redirect ONLY for the bootstrap call, then restore, so check
# 6c below still reads exactly the journal it read before. No assertion changes.
import state.journal as _journal
_saved_journal = _journal.EXECUTION_LOG_FILE
_saved_paper_state = p.PAPER_TRADE_STATE_FILE
_journal.EXECUTION_LOG_FILE = os.path.join(_STATE_DIR, "bootstrap_journal.csv")
p.PAPER_TRADE_STATE_FILE = os.path.join(
    _STATE_DIR, "paper_trade_state_stock_1h.json")
try:
    _eb.bootstrap({"pending_orders": {}})
finally:
    _journal.EXECUTION_LOG_FILE = _saved_journal
    p.PAPER_TRADE_STATE_FILE = _saved_paper_state

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


MOVED = ("load_paper_trade_state", "save_paper_trade_state",
         "queue_pending_paper_order", "state_is_trusted",
         "_default_paper_state", "_ensure_paper_state_defaults",
         "_backup_corrupt_state", "_PAPER_STATE_SCHEMA",
         "_STATE_TRUSTED_KEY", "PAPER_TRADE_STATE_FILE")

# 1) re-export identity: every moved name on the bot module IS the one in
#    state.paper_state (single source of truth, no divergent copy).
for n in MOVED:
    record(f"1. bot.{n} IS state.paper_state.{n}", getattr(b, n) is getattr(p, n))

# 2) no stale local definition / assignment remains in the monolith
src = open("stock_bot_1h.py", encoding="utf-8").read()
for tok in ("def load_paper_trade_state(", "def save_paper_trade_state(",
            "def queue_pending_paper_order(", "def state_is_trusted(",
            "def _default_paper_state(", "def _ensure_paper_state_defaults(",
            "def _backup_corrupt_state("):
    record(f"2. no local '{tok}...' remains in bot", tok not in src)
record("2b. PAPER_TRADE_STATE_FILE not reassigned in bot",
       "PAPER_TRADE_STATE_FILE =" not in src)
record("2c. queue_pending_paper_order call sites still present",
       src.count("queue_pending_paper_order(") >= 1)

# 3) schema unchanged: the authoritative schema keys/types match the contract
EXPECTED_SCHEMA_KEYS = ["pending_orders", "last_processed_candle_time",
                        "cooldown_remaining", "buy_reset", "sell_reset",
                        "last_submitted_bar_time", "last_client_order_id",
                        "daily_guard", "last_safety_stop_order_id",
                        "active_tp_price",
                        # P0 Phase 1: entries pulled out of pending_orders when
                        # the safety latch engaged. Retained, never executable.
                        "quarantined_orders"]
record("3. _PAPER_STATE_SCHEMA keys/order unchanged",
       list(b._PAPER_STATE_SCHEMA.keys()) == EXPECTED_SCHEMA_KEYS)
record("3b. _PAPER_STATE_SCHEMA all values are dict-type",
       all(t is dict for t in b._PAPER_STATE_SCHEMA.values()))

_cwd = os.getcwd()
os.chdir(tempfile.mkdtemp())
try:
    SF = b.PAPER_TRADE_STATE_FILE

    # 4) missing file -> trusted defaults, exactly the schema, empty pending
    if os.path.exists(SF):
        os.remove(SF)
    st = b.load_paper_trade_state()
    record("4a. missing file -> default state (schema keys present)",
           list(st.keys()) == EXPECTED_SCHEMA_KEYS)
    record("4b. missing file -> all keys empty dicts (no fabricated entries)",
           all(st[k] == {} for k in EXPECTED_SCHEMA_KEYS))
    record("4c. missing-file default is TRUSTED (normal fresh start)",
           b.state_is_trusted(st) is True)
    record("4d. no live-permission key fabricated on default state",
           not any("go_live" in str(k).lower() or "live" == str(k).lower() for k in st))

    # 5) save round-trips and atomically replaces (no .tmp left behind)
    st["cooldown_remaining"]["AAPL"] = 3
    st["buy_reset"]["AAPL"] = False
    b.save_paper_trade_state(st)
    record("5a. save wrote the state file", os.path.exists(SF))
    record("5b. no .tmp left after atomic save", not os.path.exists(SF + ".tmp"))
    reloaded = b.load_paper_trade_state()
    record("5c. round-trip preserves values",
           reloaded["cooldown_remaining"].get("AAPL") == 3
           and reloaded["buy_reset"].get("AAPL") is False)

    # 6) queue_pending_paper_order: pending_orders schema + values unchanged
    state = b._default_paper_state()
    setup = {
        "direction": "BUY", "atr": 1.5, "entry": 100.0, "sl": 98.0, "tp": 104.0,
        "position_size": 10, "risk_dollars": 20.0, "setup_rank": "A",
        "metadata": {"setup_type": "trend_pullback", "atr_regime": "normal"},
    }
    # journal writes to cwd (temp) so this is side-effect isolated
    b.queue_pending_paper_order(state, "AAPL", setup, "2026-06-06T19:00:00+00:00")
    pend = state["pending_orders"]["AAPL"]
    # Stage 2A blocker 2 relaxed this from an EXACT key set to append-only
    # growth. Strict equality cannot survive a legitimate forward addition (the
    # frozen strategy snapshot), and asserting it would have to be edited away
    # on every addition anyway. The replacement is stronger where it matters:
    # it still rejects RENAMING, DROPPING or re-typing any pre-existing key,
    # and it pins the exact set of permitted additions - an unexpected new key
    # still fails.
    _BASELINE_PENDING_KEYS = {"direction", "signal_date", "atr_at_signal",
                              "modeled_entry", "setup_rank", "metadata",
                              # P0 Phase 1: durable entry-generation stamp.
                              "entry_generation"}
    _EPOCH_PENDING_KEYS = {"strategy_epoch_id", "strategy_epoch_since_utc",
                           "strategy_epoch_config_identity",
                           "strategy_epoch_queued_at_utc",
                           # Same-session ownership: the close instant of the
                           # regular session that owns this pending.
                           "pending_session_close_utc"}
    _missing = _BASELINE_PENDING_KEYS - set(pend.keys())
    _unexpected = set(pend.keys()) - _BASELINE_PENDING_KEYS - _EPOCH_PENDING_KEYS
    record("6a. pending_orders schema grew append-only (no key dropped/renamed)",
           not _missing and not _unexpected,
           f"missing={sorted(_missing)} unexpected={sorted(_unexpected)}")
    # The frozen strategy snapshot must be present and must NOT be invented by
    # the persistence layer when the caller supplies nothing.
    record("6a2. queue without a snapshot stores BLANKS, not current config",
           all(pend.get(k) == "" for k in ("strategy_epoch_id",
                                           "strategy_epoch_since_utc",
                                           "strategy_epoch_config_identity")),
           f"epoch={pend.get('strategy_epoch_id')!r} "
           f"since={pend.get('strategy_epoch_since_utc')!r} "
           f"identity={pend.get('strategy_epoch_config_identity')!r}")
    record("6b. pending_orders values land correctly",
           pend["direction"] == "BUY" and pend["atr_at_signal"] == 1.5
           and pend["modeled_entry"] == 100.0 and pend["setup_rank"] == "A"
           and pend["signal_date"] == "2026-06-06T19:00:00+00:00"
           and pend["metadata"] == setup["metadata"])
    record("6d. pending carries the CURRENT durable entry generation",
           pend["entry_generation"] == _eb.require_generation())
    jrows = list(open(b.EXECUTION_LOG_FILE, encoding="utf-8")) if os.path.exists(b.EXECUTION_LOG_FILE) else []
    record("6c. queue_pending logged a PENDING_QUEUED journal row",
           any("PENDING_QUEUED" in r and "AAPL" in r for r in jrows))

    # 7) corrupt JSON -> backed up (original preserved), trusted default returned
    with open(SF, "w", encoding="utf-8") as f:
        f.write("{ this is not valid json ]]")
    before = open(SF, encoding="utf-8").read()
    st = b.load_paper_trade_state()
    backups = glob.glob(SF + ".corrupt.*")
    record("7a. corrupt JSON backed up to .corrupt.*", len(backups) >= 1)
    record("7b. corrupt original COPIED not moved (still on disk)",
           os.path.exists(SF) and open(SF, encoding="utf-8").read() == before)
    record("7c. corrupt -> fresh default schema state", list(st.keys()) == EXPECTED_SCHEMA_KEYS)
    for bk in backups:
        os.remove(bk)

    # 8) wrong root type (valid JSON, not an object) -> backed up + default
    with open(SF, "w", encoding="utf-8") as f:
        f.write("[1, 2, 3]")
    st = b.load_paper_trade_state()
    record("8a. wrong-root-type backed up", len(glob.glob(SF + ".corrupt.*")) >= 1)
    record("8b. wrong-root-type -> default schema state",
           isinstance(st, dict) and list(st.keys()) == EXPECTED_SCHEMA_KEYS)
    for bk in glob.glob(SF + ".corrupt.*"):
        os.remove(bk)

    # 9) UNREADABLE file (bad encoding) -> UNTRUSTED, fail-closed, NOT saved
    with open(SF, "wb") as f:
        f.write(b"\xff\xfe\x00not valid utf-8 \xff")
    raw_before = open(SF, "rb").read()
    st = b.load_paper_trade_state()
    record("9a. unreadable file -> state_is_trusted False (fail-closed)",
           b.state_is_trusted(st) is False)
    record("9b. untrusted state carries the _state_trusted=False sentinel",
           st.get(b._STATE_TRUSTED_KEY) is False)
    # saving an untrusted state must NOT overwrite the (possibly intact) file
    b.save_paper_trade_state(st)
    record("9c. untrusted save did NOT overwrite on-disk file",
           open(SF, "rb").read() == raw_before)
    os.remove(SF)

    # 10) state_is_trusted behavior unchanged across input shapes
    record("10a. dict w/o sentinel -> trusted", b.state_is_trusted({"x": 1}) is True)
    record("10b. dict w/ sentinel False -> untrusted",
           b.state_is_trusted({b._STATE_TRUSTED_KEY: False}) is False)
    record("10c. non-dict -> not trusted (fail-closed)",
           b.state_is_trusted(None) is False and b.state_is_trusted([]) is False)

    # 11) legacy / dirty state repaired exactly as before
    legacy = {"balance": 9999, "pending_orders": ["wrong", "type"], "buy_reset": {"AAPL": True}}
    fixed = b._ensure_paper_state_defaults(legacy)
    record("11a. legacy 'balance' key dropped", "balance" not in fixed)
    record("11b. wrong-typed key coerced to default type",
           isinstance(fixed["pending_orders"], dict) and fixed["pending_orders"] == {})
    record("11c. all schema keys present after repair",
           all(k in fixed for k in EXPECTED_SCHEMA_KEYS))
    record("11d. existing valid key preserved through repair",
           fixed["buy_reset"] == {"AAPL": True})

    # 12) no live permission is created by any missing/dirty state path
    record("12. GO_LIVE stays False after all dirty loads (no live granted)",
           getattr(b, "GO_LIVE", False) is False)
finally:
    os.chdir(_cwd)

print("\n=== paper-state extraction (Stage 4) verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
