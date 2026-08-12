"""strategy_epoch_config_identity must survive the whole trade lifecycle.

The identity of the epoch-defining config subset is frozen when an entry is
QUEUED. Before this fix it lived only in the pending record, which is DELETED
when the order fills - so the moment a trade succeeded, the very thing the
identity exists to prove became unrecoverable.

It must now flow, unchanged, through:

    pending -> PENDING_QUEUED -> ORDER_SUBMITTED -> telemetry ENTRY -> export

and must NEVER be recomputed from the configuration that happens to be current
at fill or export time. An identity that cannot be proven stays blank.

Every path here is a pytest tmp_path. Nothing runs the bot, the exporter,
run_analysis.py or Alpaca; nothing reads or writes the production journal,
closed_trades.csv, paper state or telemetry file.
"""

from __future__ import annotations

import csv
import datetime
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot_config                                       # noqa: E402
import export_closed_trades as exporter                 # noqa: E402
from state import execution_telemetry as tel            # noqa: E402
from state import journal as journal_mod                # noqa: E402
from state import paper_state                           # noqa: E402

try:
    import pytest
except ImportError:                                     # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


UTC = datetime.timezone.utc
FIELD = "strategy_epoch_config_identity"
EPOCH_ID = "A_PLUS_B_PAPER_V1"
SINCE = "2026-08-06T22:18:52Z"
NOW = datetime.datetime(2026, 8, 10, 18, 49, tzinfo=UTC)

IDENTITY_X = "a" * 64          # frozen at queue time
IDENTITY_Y = "b" * 64          # config moved on afterwards; must never appear


class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _queue(monkeypatch, tmp_path, **snapshot):
    """Drive the REAL queue path with every side effect redirected to tmp."""
    import execution.broker_guard as bg
    import execution.safety_latch as sl
    from state import entry_barrier

    monkeypatch.setattr(bg, "mutation_lock", lambda *a, **k: _FakeLock())
    monkeypatch.setattr(bg, "_safe_environment", lambda: "test")
    monkeypatch.setattr(sl, "entry_block_reasons", lambda *a, **k: [])
    monkeypatch.setattr(entry_barrier, "require_generation", lambda: "gen-abc")
    monkeypatch.setattr(paper_state, "PAPER_TRADE_STATE_FILE",
                        str(tmp_path / "paper_state.json"))
    monkeypatch.setattr(journal_mod, "EXECUTION_LOG_FILE",
                        str(tmp_path / "journal.csv"))
    monkeypatch.setattr(journal_mod, "_JOURNAL_MIGRATION_DONE", False)

    state = paper_state._default_paper_state()
    setup = {"direction": "SELL", "atr": 2.43, "entry": 306.97, "sl": 310.61,
             "tp": 302.10, "position_size": 33, "risk_dollars": 120.73,
             "setup_rank": "B", "metadata": {"atr_regime": "normal"}}
    ok = paper_state.queue_pending_paper_order(
        state, "AAPL", setup, "2026-08-10T15:00:00+00:00", **snapshot)
    return ok, state, tmp_path / "journal.csv"


def _journal_rows(path):
    return list(csv.DictReader(open(path, newline="", encoding="utf-8")))


# =========================================================================
# 1. queue-time freeze
# =========================================================================
def test_pending_receives_the_supplied_identity(monkeypatch, tmp_path):
    ok, state, _ = _queue(monkeypatch, tmp_path,
                          strategy_epoch_id=EPOCH_ID,
                          strategy_epoch_since_utc=SINCE,
                          strategy_epoch_config_identity=IDENTITY_X)
    assert_true(ok is True, "the entry must queue")
    pending = state["pending_orders"]["AAPL"]
    assert_true(pending[FIELD] == IDENTITY_X,
                f"pending must carry the frozen identity: {pending.get(FIELD)!r}")


def test_paper_state_never_computes_the_identity_itself(monkeypatch, tmp_path):
    """Omitting the snapshot must yield blank, never the live config hash."""
    _, state, _ = _queue(monkeypatch, tmp_path)
    pending = state["pending_orders"]["AAPL"]
    assert_true(pending[FIELD] == "",
                f"a missing snapshot must stay blank: {pending[FIELD]!r}")
    assert_true(pending[FIELD] != bot_config.STRATEGY_EPOCH_CONFIG_IDENTITY,
                "the persistence layer must not fall back to current config")


# =========================================================================
# 2-4. propagation, and immunity to a later config change
# =========================================================================
def test_identity_propagates_unchanged_after_the_config_moves_on(monkeypatch, tmp_path):
    """The whole point: queue under X, config becomes Y, everything says X."""
    _, state, journal_path = _queue(
        monkeypatch, tmp_path,
        strategy_epoch_id=EPOCH_ID, strategy_epoch_since_utc=SINCE,
        strategy_epoch_config_identity=IDENTITY_X)
    pending = state["pending_orders"]["AAPL"]

    # ---- the operator changes the config while the order is still pending ----
    monkeypatch.setattr(bot_config, "STRATEGY_EPOCH_CONFIG_IDENTITY", IDENTITY_Y)

    # ---- the fill path reads ONLY the frozen pending record ----
    frozen = str(pending.get(FIELD) or pending.get("config_identity") or "")
    journal_mod.append_execution_journal(
        "ORDER_SUBMITTED", "AAPL", direction="SELL", status="submitted",
        client_order_id="coid-1", setup_rank="B",
        strategy_epoch_id=EPOCH_ID, strategy_epoch_config_identity=frozen)

    record = tel.build_entry_record(
        client_order_id="coid-1", entry_order_id="eoid-1", symbol="AAPL",
        side="SELL", qty=33, entry_fill=306.79, sl=310.23, tp=301.72,
        risk_per_share=3.647, entry_timestamp=NOW, setup_rank="B",
        strategy_epoch=EPOCH_ID, strategy_epoch_since=SINCE,
        strategy_epoch_config_identity=frozen)

    rows = _journal_rows(journal_path)
    queued = [r for r in rows if r["event_type"] == "PENDING_QUEUED"][0]
    submitted = [r for r in rows if r["event_type"] == "ORDER_SUBMITTED"][0]

    chain = {
        "pending": pending[FIELD],
        "PENDING_QUEUED": queued[FIELD],
        "ORDER_SUBMITTED": submitted[FIELD],
        "telemetry_ENTRY": record[FIELD],
    }
    assert_true(set(chain.values()) == {IDENTITY_X},
                f"the identity chain must be unbroken: {chain}")
    assert_true(IDENTITY_Y not in set(chain.values()),
                f"the NEW identity must appear nowhere: {chain}")
    assert_true(bot_config.STRATEGY_EPOCH_CONFIG_IDENTITY == IDENTITY_Y,
                "the config really did change mid-flight")


def test_pending_queued_journal_row_carries_the_identity(monkeypatch, tmp_path):
    _, _, journal_path = _queue(
        monkeypatch, tmp_path, strategy_epoch_id=EPOCH_ID,
        strategy_epoch_since_utc=SINCE,
        strategy_epoch_config_identity=IDENTITY_X)
    rows = _journal_rows(journal_path)
    queued = [r for r in rows if r["event_type"] == "PENDING_QUEUED"]
    assert_true(len(queued) == 1, f"expected one PENDING_QUEUED: {rows}")
    assert_true(queued[0][FIELD] == IDENTITY_X,
                f"PENDING_QUEUED must persist the identity: {queued[0][FIELD]!r}")


def test_telemetry_entry_carries_the_identity():
    record = tel.build_entry_record(
        client_order_id="c", entry_order_id="e", symbol="AAPL", side="SELL",
        qty=33, entry_fill=306.79, sl=310.23, tp=301.72, risk_per_share=3.6,
        entry_timestamp=NOW, setup_rank="B", strategy_epoch=EPOCH_ID,
        strategy_epoch_since=SINCE, strategy_epoch_config_identity=IDENTITY_X)
    assert_true(record[FIELD] == IDENTITY_X, repr(record.get(FIELD)))


def test_telemetry_entry_identity_defaults_to_none_not_current_config():
    record = tel.build_entry_record(
        client_order_id="c", entry_order_id="e", symbol="AAPL", side="SELL",
        qty=33, entry_fill=306.79, sl=310.23, tp=301.72, risk_per_share=3.6,
        entry_timestamp=NOW, setup_rank="B", strategy_epoch=EPOCH_ID,
        strategy_epoch_since=SINCE)
    assert_true(record[FIELD] is None,
                f"an unsupplied identity must be None: {record[FIELD]!r}")
    assert_true(record[FIELD] != bot_config.STRATEGY_EPOCH_CONFIG_IDENTITY,
                "telemetry must never substitute the live config identity")


# =========================================================================
# 5. closed-trade propagation
# =========================================================================
def test_exporter_carries_the_identity_from_the_journal(tmp_path):
    """The export join copies the ORDER_SUBMITTED value verbatim."""
    assert_true(FIELD in exporter.FIELDS, "closed_trades schema must carry it")
    assert_true(FIELD in exporter._SETUP_METADATA_FIELDS,
                "the join must carry it from the journal row")
    assert_true(exporter.FIELDS[-1] == FIELD,
                f"it must be the LAST column: {exporter.FIELDS[-3:]}")

    journal = tmp_path / "journal.csv"
    with open(journal, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=journal_mod._EXECUTION_JOURNAL_FIELDS)
        w.writeheader()
        row = {k: "" for k in journal_mod._EXECUTION_JOURNAL_FIELDS}
        row.update({"event_type": "ORDER_SUBMITTED", "symbol": "AAPL",
                    "client_order_id": "coid-1", "setup_rank": "B",
                    "entry": "306.59", "sl": "310.23", "tp": "301.72",
                    "qty": "33", "strategy_epoch_id": EPOCH_ID,
                    FIELD: IDENTITY_X})
        w.writerow(row)

    lookup = exporter._build_journal_lookup(str(journal))
    assert_true("coid-1" in lookup, f"join failed: {lookup}")
    assert_true(lookup["coid-1"][FIELD] == IDENTITY_X,
                f"exported identity must be the frozen one: {lookup['coid-1']}")


def test_exporter_leaves_a_pre_fix_entry_row_blank(tmp_path):
    """A journal row written before this column exists must export blank."""
    old_fields = [f for f in journal_mod._EXECUTION_JOURNAL_FIELDS if f != FIELD]
    journal = tmp_path / "journal_old.csv"
    with open(journal, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=old_fields)
        w.writeheader()
        row = {k: "" for k in old_fields}
        row.update({"event_type": "ORDER_SUBMITTED", "symbol": "AAPL",
                    "client_order_id": "legacy-1", "setup_rank": "B",
                    "strategy_epoch_id": EPOCH_ID})
        w.writerow(row)

    lookup = exporter._build_journal_lookup(str(journal))
    assert_true(lookup["legacy-1"][FIELD] == "",
                f"a pre-fix row must export blank: {lookup['legacy-1'][FIELD]!r}")
    assert_true(lookup["legacy-1"][FIELD] != bot_config.STRATEGY_EPOCH_CONFIG_IDENTITY,
                "the exporter must never substitute today's identity")


# =========================================================================
# 6. legacy / missing data policy
# =========================================================================
def test_legacy_pending_without_the_field_stays_blank():
    legacy = {"setup_rank": "B", "direction": "SELL",
              "signal_date": "2026-08-10T15:00:00+00:00"}
    frozen = str(legacy.get(FIELD) or legacy.get("config_identity") or "")
    assert_true(frozen == "", "a legacy pending must yield a BLANK identity")
    assert_true(frozen != bot_config.STRATEGY_EPOCH_CONFIG_IDENTITY,
                "a legacy pending must never inherit the current identity")


def test_pending_written_under_the_previous_key_name_is_still_honoured():
    """Reading a record's OWN frozen value under its old key is not inference."""
    legacy = {"setup_rank": "B", "config_identity": IDENTITY_X}
    frozen = str(legacy.get(FIELD) or legacy.get("config_identity") or "")
    assert_true(frozen == IDENTITY_X,
                f"the record's own frozen value must be read: {frozen!r}")


def test_fill_path_reads_only_the_pending_record():
    source = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    assert_true(f'strategy_epoch_config_identity={FIELD.upper()}' not in source,
                "the fill path must not reference a module-level identity")
    assert_true("STRATEGY_EPOCH_CONFIG_IDENTITY" not in source,
                "the fill path must never read the live config identity")
    assert_true("strategy_epoch_config_identity()" not in source,
                "the fill path must never recompute the identity")
    assert_true('pending.get("strategy_epoch_config_identity")' in source,
                "the identity must come from the pending record")
    assert_true(f"strategy_epoch_config_identity=PENDING_CONFIG_IDENTITY" in source,
                "the frozen value must be passed onward")


def test_identity_is_computed_in_exactly_one_place():
    """No post-queue recomputation may exist anywhere in the write path."""
    for rel in ("orchestration/entry_flow.py", "state/paper_state.py",
                "state/journal.py", "state/execution_telemetry.py",
                "export_closed_trades.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert_true("strategy_epoch_config_identity(" not in source,
                    f"{rel} must not call the identity function")
        assert_true("import bot_config" not in source,
                    f"{rel} must not import the config seam")


def test_queue_call_site_supplies_the_identity_once():
    source = (ROOT / "stock_bot_1h.py").read_text(encoding="utf-8")
    assert_true("strategy_epoch_config_identity=STRATEGY_EPOCH_CONFIG_IDENTITY" in source,
                "the bot must supply the frozen identity at queue time")
    assert_true(source.count("STRATEGY_EPOCH_CONFIG_IDENTITY") == 2,
                "the identity constant must be imported once and used once "
                "(at the queue call site only)")


# =========================================================================
# 9. telemetry idempotency / conflict semantics
# =========================================================================
def _entry(identity):
    return tel.build_entry_record(
        client_order_id="COID-1", entry_order_id="EOID-1", symbol="AAPL",
        side="SELL", qty=33, entry_fill=306.79, sl=310.23, tp=301.72,
        risk_per_share=3.6, entry_timestamp=NOW, setup_rank="B",
        strategy_epoch=EPOCH_ID, strategy_epoch_since=SINCE,
        strategy_epoch_config_identity=identity)


def test_identical_payload_appends_exactly_once(tmp_path):
    path = str(tmp_path / "telemetry.jsonl")
    tel.append_event(path, _entry(IDENTITY_X))
    tel.append_event(path, _entry(IDENTITY_X))
    lines = [l for l in open(path, encoding="utf-8").read().splitlines() if l.strip()]
    assert_true(len(lines) == 1,
                f"an identical re-emit must not duplicate: {len(lines)} lines")
    assert_true(json.loads(lines[0])[FIELD] == IDENTITY_X, lines[0])


def test_changed_identity_is_a_conflict_not_a_duplicate(tmp_path):
    path = str(tmp_path / "telemetry.jsonl")
    tel.append_event(path, _entry(IDENTITY_X))
    raised = False
    try:
        tel.append_event(path, _entry(IDENTITY_Y))
    except tel.TelemetryConflictError:
        raised = True
    assert_true(raised, "a changed config identity must raise a conflict")
    lines = [l for l in open(path, encoding="utf-8").read().splitlines() if l.strip()]
    assert_true(len(lines) == 1, "a conflicting emit must write nothing")
    assert_true(json.loads(lines[0])[FIELD] == IDENTITY_X,
                "the original record must be untouched")


def test_event_id_is_unaffected_by_the_new_field():
    """Determinism must not depend on the identity."""
    a = _entry(IDENTITY_X)
    b = _entry(IDENTITY_Y)
    assert_true(a["event_id"] == b["event_id"],
                "event_id must stay keyed on client_order_id + entry_order_id")
    assert_true(a["event_id"] == tel.entry_event_id("COID-1", "EOID-1"),
                "event_id must remain the documented deterministic value")


def test_no_new_telemetry_event_type_was_introduced():
    record = _entry(IDENTITY_X)
    assert_true(record["event"] == tel.EVENT_ENTRY,
                f"unexpected event kind: {record['event']!r}")


# =========================================================================
# 10. no behaviour change
# =========================================================================
def test_queue_decision_is_identical_with_and_without_the_identity(monkeypatch, tmp_path):
    """The new field must not influence any trading decision or value."""
    (tmp_path / "x").mkdir()
    (tmp_path / "n").mkdir()
    ok_x, state_x, _ = _queue(monkeypatch, tmp_path / "x",
                              strategy_epoch_id=EPOCH_ID,
                              strategy_epoch_since_utc=SINCE,
                              strategy_epoch_config_identity=IDENTITY_X)
    ok_none, state_none, _ = _queue(monkeypatch, tmp_path / "n",
                                    strategy_epoch_id=EPOCH_ID,
                                    strategy_epoch_since_utc=SINCE)
    assert_true(ok_x == ok_none is True, "the queue decision must not differ")

    a = dict(state_x["pending_orders"]["AAPL"])
    b = dict(state_none["pending_orders"]["AAPL"])
    for volatile in (FIELD, "strategy_epoch_queued_at_utc"):
        a.pop(volatile, None)
        b.pop(volatile, None)
    assert_true(a == b,
                f"only the identity may differ:\n{a}\n{b}")
    # Every trading-relevant value is byte-identical.
    for key in ("direction", "signal_date", "atr_at_signal", "modeled_entry",
                "setup_rank", "metadata", "entry_generation"):
        assert_true(a[key] == b[key], f"{key} differs: {a[key]!r} vs {b[key]!r}")


def test_identity_is_absent_from_every_decision_path():
    """No gate, sizing or eligibility check may read the identity."""
    for rel in ("live_gates.py", "analysis/strategy_epoch.py",
                "analysis/live_readiness.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert_true(FIELD not in source,
                    f"{rel} must not consult the config identity")

    flow = (ROOT / "orchestration" / "entry_flow.py").read_text(encoding="utf-8")
    idx = flow.index("PENDING_CONFIG_IDENTITY")
    # Every use must be a print or a keyword argument - never a condition.
    for line in flow.splitlines():
        if "PENDING_CONFIG_IDENTITY" not in line:
            continue
        stripped = line.strip()
        assert_true(not stripped.startswith(("if ", "elif ", "while ", "assert ")),
                    f"the identity must never gate execution: {stripped}")
        assert_true(" return " not in stripped,
                    f"the identity must never decide a return: {stripped}")
    assert_true(idx > 0, "sanity: the identity is referenced in the fill path")


def test_journal_schema_growth_is_purely_additive():
    fields = list(journal_mod._EXECUTION_JOURNAL_FIELDS)
    # "LAST" was true when this column was added; the schema has since grown
    # again. The durable invariant is append-only: present exactly once, with
    # nothing inserted before it.
    assert_true(FIELD in fields, f"must be present: {fields[-4:]}")
    assert_true(fields.count(FIELD) == 1, "exactly one such column")
    assert_true(fields[fields.index(FIELD) + 1:] == ["pending_session_close_utc"],
                f"unexpected columns after {FIELD}: {fields[fields.index(FIELD) + 1:]}")
    assert_true(len(fields) == len(set(fields)), "no duplicate column")
    # Nothing before the new column moved. Anchored relative to FIELD rather
    # than to a fixed offset from the end, so a later additive column cannot
    # make this assertion silently drift onto the wrong pair.
    assert_true(fields[fields.index(FIELD) - 1] == "strategy_epoch_id",
                f"the preceding column must be unchanged: "
                f"{fields[fields.index(FIELD) - 1:fields.index(FIELD) + 1]}")
