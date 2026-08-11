"""GUI summary-parser and config-display regression tests.

Covers three defects found by a fresh audit of the desktop control panel. All
three are SUPERVISION-LAYER defects: the trading engine behaved correctly and
is not touched by any of this.

DEFECT 1 - equity end was overwritten by the equity delta
    A generic ``equity[^0-9-]{0,20}(number)`` pattern matched three lines in a
    healthy run:

        [ALPACA EQUITY START] $96581.87
        [ALPACA EQUITY END] $96581.87
        [EQUITY DELTA] +$0.00 (start=$96581.87 -> end=$96581.87)

    The last match won, so the delta line's own "0.00" became equity_end and
    the panel reported a fabricated ``equity_delta = -96581.87`` for a run whose
    own log said ``+$0.00``.

DEFECT 2 - every normal clean run was reported as a broker failure
    classify_run required open_positions/open_orders to be positively parsed,
    but the parser only understood the ACCOUNT CLEANUP MODE tokens
    (``open_positions=[...]`` / ``working_orders=[...]``), which a normal run
    never prints. A normal run prints instead:

        Symbols with open Alpaca positions: NONE
        Symbols with open Alpaca orders: NONE

    So every healthy run classified FAILED_BROKER_STATE_UNKNOWN, and an idle
    panel that had never launched anything did too.

DEFECT 3 - config-read failure presented as a valid empty configuration
    read_config() returned ``symbols = {trade, watch, disabled}`` on success but
    a bare ``symbols = []`` on failure, so the frontend rendered every symbol
    group as "none" - visually identical to a genuinely empty universe.

These tests drive the REAL gui_backend code, and the last group parses the REAL
logs under logs/gui_runs/ when they are present.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_backend.controller import DesktopApi            # noqa: E402
from gui_backend.process_manager import ProcessManager   # noqa: E402
from gui_backend.status_reader import (                  # noqa: E402
    StatusReader, UNKNOWN, FAILURE_STATUSES, UNVERIFIED_STATUSES,
    CONFIG_OK, CONFIG_UNREADABLE, empty_symbols,
    STATUS_OK, STATUS_FAILED, STATUS_STOPPED, STATUS_NO_RUN,
    STATUS_INCOMPLETE_SUMMARY, STATUS_FAILED_BROKER_AUTH,
    STATUS_FAILED_BROKER_STATE_UNKNOWN, STATUS_CHILD_BROKER_AUTH_MISMATCH,
)

try:
    import pytest
except ImportError:                                      # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


class FakeConfig:
    TRADING_MODE = "paper"
    GO_LIVE = False
    B_TIER_TRADE_ENABLED = False
    RISK_PER_TRADE = 0.005
    MAX_OPEN_PLUS_PENDING = 2
    TRADE_SYMBOLS = ["AAPL", "MSFT"]
    WATCH_SYMBOLS = ["GOOGL"]
    DISABLED_SYMBOLS = []
    DATA_SOURCE = "alpaca"
    MAX_PENDING_AGE_HOURS = 6
    STRATEGY_VERSION = "STOCK_1H_V1"


class FakeLatch:
    def entry_verdict(self, identity, path=None):
        return None


class FakeBarrier:
    def read_generation(self):
        return ("t", "OK", "")


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid
        self.stdout = iter([])

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


def _reader(tmp_path, config_module=FakeConfig):
    return StatusReader(tmp_path, config_module=config_module,
                        latch_module=FakeLatch(), barrier_module=FakeBarrier(),
                        runtime_module=config_module)


def _api(tmp_path, config_module=FakeConfig):
    (tmp_path / "stock_bot_1h.py").write_text("# fake\n", encoding="utf-8")
    manager = ProcessManager(tmp_path, popen=lambda argv, **kw: FakeProc(),
                             environ={"PATH": "x"})
    return DesktopApi(tmp_path, process_manager=manager,
                      status_reader=_reader(tmp_path, config_module))


def _lines(*texts):
    return [{"text": t} for t in texts]


# The exact shape of a real clean run, taken verbatim from
# logs/gui_runs/20260804_042248.log.
CLEAN_RUN = (
    "[ALPACA EQUITY START] $96581.87",
    "[PORTFOLIO] slots_used=0/2 alpaca_slots=0 pending=[]",
    "",
    "=== RUN SUMMARY (1h) ===",
    "Alpaca orders submitted this run: NONE",
    "Symbols with open Alpaca positions: NONE",
    "Symbols with open Alpaca orders: NONE",
    "[ALPACA EQUITY END] $96581.87",
    "[EQUITY DELTA] +$0.00 (start=$96581.87 -> end=$96581.87)",
)

CLEAN_RECORD = {"exit_code": 0, "status": "ok", "manually_stopped": False,
                "started_at": "2026-08-04T01:22:48+00:00",
                "ended_at": "2026-08-04T01:23:14+00:00"}


# =========================================================================
# 1. the required end-to-end expectation
# =========================================================================
def test_representative_clean_run_matches_the_required_output(tmp_path):
    """The single expectation the whole change exists to satisfy."""
    summary = _reader(tmp_path).summarize_run(_lines(*CLEAN_RUN), CLEAN_RECORD)

    assert_true(summary["status"] == STATUS_OK,
                "a clean run must be OK, got %r" % summary["status"])
    assert_true(summary["failed"] is False, "a clean run is not a failure")
    assert_true(summary["equity_start"] == 96581.87,
                "equity_start: %r" % (summary["equity_start"],))
    assert_true(summary["equity_end"] == 96581.87,
                "equity_end must come from the END line, got %r"
                % (summary["equity_end"],))
    assert_true(summary["equity_delta"] == 0.00,
                "equity_delta: %r" % (summary["equity_delta"],))
    assert_true(summary["open_positions_display"] == "NONE",
                "open_positions: %r" % (summary["open_positions_display"],))
    assert_true(summary["open_orders_display"] == "NONE",
                "open_orders: %r" % (summary["open_orders_display"],))
    assert_true(summary["parser_warnings"] == [],
                "a clean run must produce no parser warnings: %r"
                % (summary["parser_warnings"],))


def test_the_exact_reported_defect_no_longer_reproduces(tmp_path):
    """The fabricated -96581.87 delta must be gone."""
    summary = _reader(tmp_path).summarize_run(_lines(*CLEAN_RUN), CLEAN_RECORD)
    assert_true(summary["equity_end"] != 0.0,
                "equity_end must never be the delta's 0.00")
    assert_true(summary["equity_delta"] != -96581.87,
                "the fabricated delta must never reappear: %r"
                % (summary["equity_delta"],))
    assert_true(summary["status"] != STATUS_FAILED_BROKER_STATE_UNKNOWN,
                "a clean run must not be reported as a broker failure")


# =========================================================================
# 2. equity parsing (defect 1)
# =========================================================================
def test_delta_line_cannot_populate_or_overwrite_either_end(tmp_path):
    """The delta line carries 'start=$... -> end=$...' and must be ignored."""
    summary = _reader(tmp_path).summarize_run(
        _lines("[EQUITY DELTA] +$0.00 (start=$12345.67 -> end=$76543.21)",
               "Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE"),
        {"exit_code": 0})
    assert_true(summary["equity_start"] == UNKNOWN,
                "a delta line must not populate the start: %r"
                % (summary["equity_start"],))
    assert_true(summary["equity_end"] == UNKNOWN,
                "a delta line must not populate the end: %r"
                % (summary["equity_end"],))
    assert_true(summary["equity_delta"] == UNKNOWN,
                "no delta without both parsed ends: %r"
                % (summary["equity_delta"],))
    assert_true(summary["equity_end"] not in (0, 0.0, "0", 76543.21),
                "no value from the delta line may leak into the end")


def test_delta_line_after_the_end_line_cannot_overwrite_it(tmp_path):
    """Ordering regression: the delta is printed LAST in a real run."""
    summary = _reader(tmp_path).summarize_run(
        _lines("[ALPACA EQUITY START] $1000.00",
               "[ALPACA EQUITY END] $1250.50",
               "[EQUITY DELTA] +$250.50 (start=$1000.00 -> end=$1250.50)",
               "Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE"),
        {"exit_code": 0})
    assert_true(summary["equity_end"] == 1250.5,
                "the END line must survive a later delta line: %r"
                % (summary["equity_end"],))
    assert_true(summary["equity_delta"] == 250.5, repr(summary["equity_delta"]))
    assert_true(summary["parser_warnings"] == [],
                "an agreeing delta is not a warning: %r"
                % (summary["parser_warnings"],))


def test_missing_end_remains_unknown(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("[ALPACA EQUITY START] $96581.87",
               "Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE"),
        {"exit_code": 0})
    assert_true(summary["equity_start"] == 96581.87, repr(summary))
    assert_true(summary["equity_end"] == UNKNOWN,
                "a missing end stays UNKNOWN: %r" % (summary["equity_end"],))
    assert_true(summary["equity_delta"] == UNKNOWN,
                "no delta from one end: %r" % (summary["equity_delta"],))


def test_missing_start_remains_unknown(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("[ALPACA EQUITY END] $96581.87"), {"exit_code": 0})
    assert_true(summary["equity_start"] == UNKNOWN, repr(summary["equity_start"]))
    assert_true(summary["equity_end"] == 96581.87, repr(summary["equity_end"]))
    assert_true(summary["equity_delta"] == UNKNOWN, repr(summary["equity_delta"]))


def test_explicit_zero_on_an_exact_end_line_is_a_valid_zero(tmp_path):
    """A real $0.00 is a number, not a missing value."""
    summary = _reader(tmp_path).summarize_run(
        _lines("[ALPACA EQUITY START] $500.00",
               "[ALPACA EQUITY END] $0.00",
               "Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE"),
        {"exit_code": 0})
    assert_true(summary["equity_end"] == 0.0,
                "an explicit $0.00 end must parse as zero: %r"
                % (summary["equity_end"],))
    assert_true(summary["equity_end"] != UNKNOWN,
                "an explicit zero is not 'unparsed'")
    assert_true(summary["equity_delta"] == -500.0,
                "the delta must follow from the real values: %r"
                % (summary["equity_delta"],))


def test_explicit_zero_on_an_exact_start_line_is_a_valid_zero(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("[ALPACA EQUITY START] $0.00",
               "[ALPACA EQUITY END] $10.00"), {"exit_code": 0})
    assert_true(summary["equity_start"] == 0.0, repr(summary["equity_start"]))
    assert_true(summary["equity_delta"] == 10.0, repr(summary["equity_delta"]))


def test_conflicting_delta_keeps_the_parsed_ends_and_warns(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("[ALPACA EQUITY START] $1000.00",
               "[ALPACA EQUITY END] $1200.00",
               "[EQUITY DELTA] +$999.99 (start=$1000.00 -> end=$1200.00)",
               "Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE"),
        {"exit_code": 0})
    assert_true(summary["equity_start"] == 1000.0, repr(summary["equity_start"]))
    assert_true(summary["equity_end"] == 1200.0,
                "the independently parsed end must be retained: %r"
                % (summary["equity_end"],))
    assert_true(summary["equity_delta"] == 200.0,
                "a conflicting delta must fall back to arithmetic: %r"
                % (summary["equity_delta"],))
    assert_true("EQUITY_DELTA_MISMATCH" in summary["parser_warnings"],
                "the conflict must be reported: %r"
                % (summary["parser_warnings"],))


def test_negative_delta_is_parsed_with_its_sign(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("[ALPACA EQUITY START] $1000.00",
               "[ALPACA EQUITY END] $750.25",
               "[EQUITY DELTA] -$249.75 (start=$1000.00 -> end=$750.25)",
               "Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE"),
        {"exit_code": 0})
    assert_true(summary["equity_delta"] == -249.75,
                "a negative delta must keep its sign: %r"
                % (summary["equity_delta"],))
    assert_true(summary["parser_warnings"] == [],
                "the signed delta agrees with the ends: %r"
                % (summary["parser_warnings"],))


def test_generic_equity_text_never_contributes_a_value(tmp_path):
    """Positional matching is gone: only the anchored lines count."""
    summary = _reader(tmp_path).summarize_run(
        _lines("[ACCOUNT] equity=111.11",
               "portfolio equity is 222.22",
               "[CFG] equity_curve=333.33"),
        {"exit_code": 0})
    assert_true(summary["equity_start"] == UNKNOWN,
                "generic text must not set the start: %r"
                % (summary["equity_start"],))
    assert_true(summary["equity_end"] == UNKNOWN,
                "generic text must not set the end: %r"
                % (summary["equity_end"],))


def test_equity_values_with_thousands_separators_parse(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("[ALPACA EQUITY START] $1,234.50",
               "[ALPACA EQUITY END] $1,334.50"), {"exit_code": 0})
    assert_true(summary["equity_start"] == 1234.5, repr(summary["equity_start"]))
    assert_true(summary["equity_delta"] == 100.0, repr(summary["equity_delta"]))


# =========================================================================
# 3. broker-state summary parsing (defect 2)
# =========================================================================
def test_none_is_a_verified_empty_state_not_unknown(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE"),
        {"exit_code": 0})
    assert_true(summary["open_positions"] == [], repr(summary["open_positions"]))
    assert_true(summary["open_orders"] == [], repr(summary["open_orders"]))
    assert_true(summary["positions_verified"] is True,
                "NONE means the query completed: %r" % (summary,))
    assert_true(summary["orders_verified"] is True, repr(summary))
    assert_true(summary["open_positions_display"] == "NONE",
                repr(summary["open_positions_display"]))
    assert_true(summary["status"] == STATUS_OK, repr(summary["status"]))


def test_symbol_lists_are_parsed_as_verified_state(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("Symbols with open Alpaca positions: AAPL, MSFT",
               "Symbols with open Alpaca orders: AAPL, MSFT"),
        {"exit_code": 0})
    assert_true(summary["open_positions"] == ["AAPL", "MSFT"],
                repr(summary["open_positions"]))
    assert_true(summary["open_orders"] == ["AAPL", "MSFT"],
                repr(summary["open_orders"]))
    assert_true(summary["positions_verified"] is True
                and summary["orders_verified"] is True, repr(summary))
    assert_true(summary["open_positions_display"] == "AAPL, MSFT",
                repr(summary["open_positions_display"]))
    assert_true(summary["status"] == STATUS_OK, repr(summary["status"]))


def test_a_normal_run_does_not_need_cleanup_mode_tokens(tmp_path):
    """The whole point of defect 2: no open_positions=[...] anywhere."""
    text = "\n".join(CLEAN_RUN)
    assert_true("open_positions=[" not in text and "working_orders=[" not in text,
                "the fixture must contain no cleanup-mode tokens")
    summary = _reader(tmp_path).summarize_run(_lines(*CLEAN_RUN), CLEAN_RECORD)
    assert_true(summary["status"] == STATUS_OK,
                "a normal run must classify OK without cleanup tokens: %r"
                % summary["status"])


def test_cleanup_mode_tokens_are_still_honoured(tmp_path):
    """The old source of truth keeps working when it IS printed."""
    summary = _reader(tmp_path).summarize_run(
        _lines("[ACCOUNT CLEANUP MODE] open_positions=['AAPL'] "
               "working_orders=[] -> new entries blocked"),
        {"exit_code": 0})
    assert_true(summary["open_positions"] == ["AAPL"],
                repr(summary["open_positions"]))
    assert_true(summary["open_orders"] == [], repr(summary["open_orders"]))
    assert_true(summary["status"] == STATUS_OK, repr(summary["status"]))


def test_only_one_of_the_two_summary_lines_is_incomplete(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("Symbols with open Alpaca positions: NONE"), {"exit_code": 0})
    assert_true(summary["positions_verified"] is True, repr(summary))
    assert_true(summary["orders_verified"] is False,
                "orders were never reported: %r" % (summary,))
    assert_true(summary["status"] == STATUS_INCOMPLETE_SUMMARY,
                "a half-observed summary is not OK: %r" % summary["status"])


def test_missing_broker_summary_is_incomplete_summary(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("Running LIVE 1h signal for: AAPL",
               "[RESULT AAPL] NO NEW TRADE"), {"exit_code": 0})
    assert_true(summary["status"] == STATUS_INCOMPLETE_SUMMARY,
                "an unobserved summary must be INCOMPLETE_SUMMARY, got %r"
                % summary["status"])
    assert_true(summary["status"] != STATUS_OK, "never OK")
    assert_true(summary["verified"] is False, repr(summary["verified"]))
    assert_true(summary["open_positions_display"] == UNKNOWN,
                "unverified state must never render NONE: %r"
                % (summary["open_positions_display"],))


def test_explicit_broker_failure_still_overrides_a_none_summary(tmp_path):
    """A NONE summary must not launder a failed broker query."""
    summary = _reader(tmp_path).summarize_run(
        _lines("Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE",
               "[ALPACA] get_orders failed: connection reset"),
        {"exit_code": 0})
    assert_true(summary["status"] == STATUS_FAILED_BROKER_STATE_UNKNOWN,
                "a failed query must win over NONE: %r" % summary["status"])
    assert_true(summary["failed"] is True, "it is a real failure")
    assert_true(summary["positions_verified"] is False
                and summary["orders_verified"] is False,
                "a failed query invalidates the summary: %r" % (summary,))
    for field in ("open_positions_display", "open_orders_display"):
        assert_true(UNKNOWN in str(summary[field]),
                    "%s must be UNKNOWN: %r" % (field, summary[field]))
        assert_true(str(summary[field]).upper() != "NONE",
                    "%s must never render NONE after a failure" % field)


def test_explicit_auth_failure_still_overrides_a_none_summary(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE",
               "[ALPACA ERROR] get_account failed: 401 Authorization Required"),
        {"exit_code": 0})
    assert_true(summary["status"] == STATUS_FAILED_BROKER_AUTH,
                "auth failure must win over NONE: %r" % summary["status"])
    assert_true(summary["failed"] is True, "it is a real failure")
    for field in ("open_positions_display", "open_orders_display"):
        assert_true(UNKNOWN in str(summary[field]),
                    "%s must be UNKNOWN after auth failure: %r"
                    % (field, summary[field]))


def test_auth_mismatch_precedence_survives_a_clean_summary(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines(*(CLEAN_RUN + ("[ALPACA ERROR] 401 unauthorized",))),
        dict(CLEAN_RECORD, preflight_ok=True))
    assert_true(summary["status"] == STATUS_CHILD_BROKER_AUTH_MISMATCH,
                "a verified preflight + child 401 is a mismatch: %r"
                % summary["status"])


def test_nonzero_exit_is_failed_even_with_a_complete_summary(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines(*CLEAN_RUN), dict(CLEAN_RECORD, exit_code=1))
    assert_true(summary["status"] == STATUS_FAILED,
                "a non-zero exit is still FAILED: %r" % summary["status"])


def test_manual_stop_is_stopped_even_with_a_complete_summary(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines(*CLEAN_RUN), dict(CLEAN_RECORD, manually_stopped=True))
    assert_true(summary["status"] == STATUS_STOPPED,
                "a stopped run is STOPPED: %r" % summary["status"])


def test_orders_submitted_mismatch_is_reported(tmp_path):
    summary = _reader(tmp_path).summarize_run(
        _lines("[ORDER SUBMITTED] AAPL buy 10",
               "Alpaca orders submitted this run: NONE",
               "Symbols with open Alpaca positions: NONE",
               "Symbols with open Alpaca orders: NONE"),
        {"exit_code": 0})
    assert_true(summary["orders_submitted"] == 1,
                "an observed submission must not be erased: %r" % (summary,))
    assert_true("ORDERS_SUBMITTED_MISMATCH" in summary["parser_warnings"],
                "the disagreement must be surfaced: %r"
                % (summary["parser_warnings"],))


# =========================================================================
# 4. no-run placeholder (defect 2, idle case)
# =========================================================================
def test_no_prior_run_is_no_run_not_a_failure(tmp_path):
    summary = _reader(tmp_path).summarize_run([], {})
    assert_true(summary["status"] == STATUS_NO_RUN,
                "an idle panel must show NO_RUN, got %r" % summary["status"])
    assert_true(summary["failed"] is False,
                "NO_RUN is not a failure: %r" % (summary,))
    assert_true(summary["status"] != STATUS_FAILED_BROKER_STATE_UNKNOWN,
                "an idle panel must not look like a failed run")
    assert_true(summary["verified"] is False,
                "NO_RUN is also not a success")


def test_no_run_reaches_the_frontend_through_the_real_api(tmp_path):
    api = _api(tmp_path)
    summary = api.get_last_run()
    assert_true(summary["status"] == STATUS_NO_RUN,
                "get_last_run before any run must be NO_RUN, got %r"
                % summary["status"])
    assert_true(summary["failed"] is False, "an idle panel is not failed")


def test_no_run_and_incomplete_are_never_success_but_never_failures():
    for status in (STATUS_NO_RUN, STATUS_INCOMPLETE_SUMMARY):
        assert_true(status in UNVERIFIED_STATUSES,
                    "%s must be in UNVERIFIED_STATUSES" % status)
        assert_true(status not in FAILURE_STATUSES,
                    "%s is not a proven failure" % status)
        assert_true(status != STATUS_OK, "%s is not success" % status)


def test_a_started_run_with_no_output_yet_is_not_no_run(tmp_path):
    """A launched run exists even before it prints anything."""
    summary = _reader(tmp_path).summarize_run(
        [], {"started_at": "2026-08-04T01:00:00+00:00", "pid": 123,
             "status": "running", "exit_code": None})
    assert_true(summary["status"] != STATUS_NO_RUN,
                "a launched run is not 'no run': %r" % summary["status"])
    assert_true(summary["status"] == "RUNNING", repr(summary["status"]))


# =========================================================================
# 5. configuration schema and display (defect 3)
# =========================================================================
class ExplodingConfig:
    """A config module whose import seam raises on every access."""

    def __getattr__(self, name):
        raise RuntimeError("config unreadable")


def _exploding_reader(tmp_path):
    reader = StatusReader(tmp_path, latch_module=FakeLatch(),
                          barrier_module=FakeBarrier())

    def _boom():
        raise ImportError("no module named bot_config")

    reader._config = _boom
    return reader


def test_config_failure_returns_the_same_schema_as_success(tmp_path):
    good = _reader(tmp_path).read_config()
    bad = _exploding_reader(tmp_path).read_config()
    assert_true(set(good) == set(bad),
                "the failure schema must match the success schema; "
                "only in good: %r, only in bad: %r"
                % (sorted(set(good) - set(bad)), sorted(set(bad) - set(good))))
    for payload, label in ((good, "success"), (bad, "failure")):
        assert_true(isinstance(payload["symbols"], dict),
                    "%s: symbols must be a mapping, got %r"
                    % (label, type(payload["symbols"]).__name__))
        assert_true(set(payload["symbols"]) == set(empty_symbols()),
                    "%s: symbol groups must be stable: %r"
                    % (label, payload["symbols"]))


def test_config_failure_is_never_a_valid_empty_configuration(tmp_path):
    bad = _exploding_reader(tmp_path).read_config()
    assert_true(bad["ok"] is False, "a failed read is not ok: %r" % (bad,))
    assert_true(bad["status"] == CONFIG_UNREADABLE,
                "the failure must be named: %r" % (bad["status"],))
    assert_true(bad["symbols_verified"] is False,
                "unread symbols are not verified: %r" % (bad,))
    assert_true(bad["error"] and bad["error_type"],
                "a safe error type must be reported: %r" % (bad,))
    assert_true(bad["trading_mode"] == UNKNOWN and bad["go_live"] == UNKNOWN,
                "an unreadable config must not read as safe: %r" % (bad,))


def test_config_success_reports_ok_and_verified_symbols(tmp_path):
    good = _reader(tmp_path).read_config()
    assert_true(good["status"] == CONFIG_OK, repr(good["status"]))
    assert_true(good["symbols_verified"] is True, repr(good))
    assert_true(good["symbols"]["trade"] == ["AAPL", "MSFT"],
                repr(good["symbols"]))
    assert_true(good["symbols"]["watch"] == ["GOOGL"], repr(good["symbols"]))


def test_unreadable_config_still_blocks_the_launch_gate(tmp_path):
    """Schema stability must not soften the fail-closed gate."""
    gate = _exploding_reader(tmp_path).safety_gate()
    assert_true(gate["allowed"] is False,
                "an unreadable config must never permit a launch: %r" % (gate,))
    assert_true(gate["reasons"], "the refusal must be explained: %r" % (gate,))


def test_config_read_recovers_after_a_transient_failure(tmp_path):
    """A later successful read must produce a healthy payload again."""
    reader = StatusReader(tmp_path, latch_module=FakeLatch(),
                          barrier_module=FakeBarrier(),
                          runtime_module=FakeConfig)
    state = {"fail": True}

    def _seam():
        if state["fail"]:
            raise ImportError("transient")
        return FakeConfig

    reader._config = _seam

    first = reader.read_config()
    assert_true(first["ok"] is False and first["status"] == CONFIG_UNREADABLE,
                "the first read must fail: %r" % (first,))
    assert_true(first["symbols"]["trade"] == [], repr(first["symbols"]))

    state["fail"] = False
    second = reader.read_config()
    assert_true(second["ok"] is True and second["status"] == CONFIG_OK,
                "the read must recover: %r" % (second,))
    assert_true(second["symbols"]["trade"] == ["AAPL", "MSFT"],
                "the recovered read must carry the real symbols: %r"
                % (second["symbols"],))


def test_get_status_carries_the_config_status_to_the_frontend(tmp_path):
    api = _api(tmp_path)
    cfg = api.get_status()["config"]
    assert_true("status" in cfg, "get_status must expose the config status")
    assert_true(cfg["status"] == CONFIG_OK, repr(cfg["status"]))
    assert_true(isinstance(cfg["symbols"], dict), repr(cfg["symbols"]))


# =========================================================================
# 6. frontend wiring (source-level, no browser available)
# =========================================================================
APP_JS = (ROOT / "gui" / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "gui" / "index.html").read_text(encoding="utf-8")


def _js_function(name):
    """Crude but sufficient: the body of a top-level `function name(...)`."""
    start = APP_JS.index("function %s(" % name)
    depth, i, started = 0, APP_JS.index("{", start), False
    for pos in range(i, len(APP_JS)):
        if APP_JS[pos] == "{":
            depth += 1
            started = True
        elif APP_JS[pos] == "}":
            depth -= 1
            if started and depth == 0:
                return APP_JS[start:pos + 1]
    raise AssertionError("could not extract %s from app.js" % name)


def test_render_config_is_reachable_from_the_poll_loop():
    """Defect 3: renderConfig used to run only from refreshAll()."""
    poll = _js_function("poll")
    assert_true("maybeRenderConfig" in poll,
                "poll() must refresh the configuration panel: %s" % poll)
    maybe = _js_function("maybeRenderConfig")
    assert_true("renderConfig(" in maybe,
                "maybeRenderConfig must be able to call renderConfig: %s" % maybe)


def test_render_config_is_still_called_from_refresh_and_boot():
    refresh = _js_function("refreshAll")
    assert_true("renderConfig(" in refresh,
                "Refresh Status must re-render the config: %s" % refresh)
    boot = _js_function("boot")
    assert_true("refreshAll(" in boot,
                "boot must run a full refresh: %s" % boot)
    assert_true("pywebviewready" in APP_JS,
                "the first render must be wired to pywebviewready")


def test_poll_interval_still_drives_the_loop():
    boot = _js_function("boot")
    assert_true(re.search(r"setInterval\(\s*poll\s*,", boot),
                "the poll loop must still be scheduled: %s" % boot)


def test_config_panel_recovers_when_the_previous_render_failed():
    maybe = _js_function("maybeRenderConfig")
    assert_true("configHealthy" in maybe,
                "a failed render must be retried on a later poll: %s" % maybe)
    assert_true("configSignature" in maybe,
                "a changed config must re-render: %s" % maybe)


def test_frontend_never_renders_a_failed_config_as_none():
    symbols_for = _js_function("symbolsFor")
    assert_true("UNKNOWN" in symbols_for,
                "an unreadable config must render UNKNOWN: %s" % symbols_for)
    assert_true("cfg.ok !== true" in symbols_for,
                "the ok flag must gate the symbol display: %s" % symbols_for)


def test_frontend_shows_a_visible_config_failure_marker():
    """The marker must be visible and unmistakable.

    OLD ASSERTION
        required the literal prefix "CONFIG: " followed by the backend status.

    WHY IT WAS REPLACED
        the GUI v2 dashboard spec requires the marker to read
        "CONFIG UNREADABLE" outright, which is strictly more legible than
        "CONFIG: UNREADABLE". Pinning the old prefix would forbid the clearer
        wording without protecting anything extra.

    REPLACEMENT INVARIANT (stronger: pins the safety property rather than the
    punctuation)
        the marker element exists, renderConfig drives it, the text names an
        unreadable config, and the marker is shown only when the BACKEND says
        the config is unhealthy.
    """
    assert_true('id="configStatus"' in INDEX_HTML,
                "the config card needs a status marker element")
    render = _js_function("renderConfig")
    assert_true("configStatus" in render,
                "renderConfig must drive the marker: %s" % render)
    assert_true("CONFIG" in render and "UNREADABLE" in render,
                "the marker must name an unreadable config: %s" % render)
    assert_true("cfg.ok === true" in render,
                "the marker must be gated on the backend ok flag: %s" % render)
    assert_true("hidden" in render,
                "the marker must be hidden while the config is healthy")


def test_frontend_knows_the_new_statuses():
    """NO_RUN and INCOMPLETE_SUMMARY must never be styled as success.

    OLD ASSERTION
        required both names to appear inside statusClass().

    WHY IT WAS REPLACED
        GUI v2 splits the mapping: statusClass() delegates to statusKind(),
        which holds the status logic. The behaviour is unchanged, but the names
        now live in the helper, so a location-based assertion fails on a pure
        refactor.

    REPLACEMENT INVARIANT (stronger: asserts the RESULT of the mapping instead
    of where the mapping lives)
        every non-success status maps to a non-success style, wherever that
        mapping is implemented.
    """
    assert_true("NO_RUN" in APP_JS and "INCOMPLETE_SUMMARY" in APP_JS,
                "the frontend must recognise the new statuses")

    # Find whichever helper performs the status -> style-kind mapping.
    mapping = None
    for name in ("statusKind", "statusClass"):
        try:
            body = _js_function(name)
        except (ValueError, AssertionError):
            continue
        if "INCOMPLETE_SUMMARY" in body or "NO_RUN" in body:
            mapping = body
            break
    assert_true(mapping is not None,
                "no helper maps NO_RUN / INCOMPLETE_SUMMARY to a style")

    for status in ("NO_RUN", "INCOMPLETE_SUMMARY"):
        assert_true(status in mapping,
                    "%s must be mapped explicitly: %s" % (status, mapping))
        # The branch that handles this status must not yield the success kind.
        branch = mapping.split(status)[1].split("\n")[0]
        for success_token in ('"ok"', '"v-ok"'):
            assert_true(success_token not in branch,
                        "%s must never render as success: %r"
                        % (status, branch))


def test_frontend_uses_the_backend_display_fields_for_broker_state():
    render = _js_function("renderSummary")
    assert_true("open_positions_display" in render
                and "open_orders_display" in render,
                "the panel must use the vetted display values: %s" % render)
    assert_true("parser_warnings" in render,
                "parser warnings must be visible: %s" % render)


# =========================================================================
# 7. the REAL logs
# =========================================================================
REAL_LOGS = sorted((ROOT / "logs" / "gui_runs").glob("*.log")) \
    if (ROOT / "logs" / "gui_runs").is_dir() else []


def test_real_gui_logs_parse_into_a_recognised_status(tmp_path):
    """Every completed real run must parse into a well-formed, known status.

    This used to assert that EVERY real log classifies OK. That was only true
    while the log directory happened to contain nothing but clean runs. The
    directory now also holds genuine fail-closed runs - e.g. a broker-auth
    failure - and demanding OK from those would mean weakening the parser to
    call a failed run healthy, which is precisely the opposite of what the
    fail-closed design exists to do.

    What is actually invariant: the parser never crashes, never emits a status
    it does not define, and never claims verified broker state it does not
    have. Clean-run expectations are asserted separately below, over the runs
    that really are clean.
    """
    if not REAL_LOGS:
        if pytest is not None:
            pytest.skip("no logs/gui_runs/*.log present")
        return

    reader = _reader(tmp_path)
    known = (FAILURE_STATUSES | UNVERIFIED_STATUSES
             | {STATUS_OK, STATUS_STOPPED, STATUS_NO_RUN})
    seen = 0
    for path in REAL_LOGS:
        raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if not any("=== RUN SUMMARY" in line for line in raw):
            continue                      # not a completed run
        seen += 1
        summary = reader.summarize_run(
            _lines(*raw), {"exit_code": 0, "status": "ok",
                           "manually_stopped": False,
                           "started_at": "2026-08-04T00:00:00+00:00"})

        assert_true(isinstance(summary, dict) and summary,
                    "%s: parser returned %r" % (path.name, summary))
        assert_true(summary["status"] in known,
                    "%s: unrecognised status %r" % (path.name, summary["status"]))
        assert_true(isinstance(summary["failed"], bool),
                    "%s: 'failed' must be a bool, got %r"
                    % (path.name, summary["failed"]))
        # `failed` must agree with the status - never a healthy flag on a
        # failure classification.
        assert_true(summary["failed"] is (summary["status"] in FAILURE_STATUSES),
                    "%s: failed=%r disagrees with status=%r"
                    % (path.name, summary["failed"], summary["status"]))
        for key in ("equity_start", "equity_end", "equity_delta",
                    "open_positions_display", "open_orders_display"):
            assert_true(key in summary, "%s: missing %r" % (path.name, key))

    assert_true(seen > 0, "no completed real run was exercised")


def test_real_fail_closed_logs_stay_failed(tmp_path):
    """A real broker-auth failure must remain blocked, never coerced to OK."""
    if not REAL_LOGS:
        if pytest is not None:
            pytest.skip("no logs/gui_runs/*.log present")
        return

    reader = _reader(tmp_path)
    checked = 0
    for path in REAL_LOGS:
        raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if not any("=== RUN SUMMARY" in line for line in raw):
            continue
        summary = reader.summarize_run(
            _lines(*raw), {"exit_code": 0, "status": "ok",
                           "manually_stopped": False,
                           "started_at": "2026-08-04T00:00:00+00:00"})
        if summary["status"] not in FAILURE_STATUSES:
            continue
        checked += 1
        assert_true(summary["failed"] is True,
                    "%s: a failure status must set failed=True" % path.name)
        assert_true(summary["status"] != STATUS_OK,
                    "%s: a failed run must never read OK" % path.name)
        # Unverifiable broker state must be reported as UNKNOWN, never as a
        # clean "NONE" that would imply a verified-empty account.
        for key in ("open_positions_display", "open_orders_display"):
            value = str(summary[key])
            if summary["status"] in (STATUS_FAILED_BROKER_AUTH,
                                     STATUS_FAILED_BROKER_STATE_UNKNOWN):
                assert_true(value.startswith(UNKNOWN),
                            "%s: %s must be UNKNOWN on an unverified broker, "
                            "got %r" % (path.name, key, value))
                assert_true(value != "NONE",
                            "%s: %s must not claim a verified-empty broker"
                            % (path.name, key))
    if checked == 0 and pytest is not None:
        pytest.skip("no real fail-closed run present to verify")


def test_real_clean_gui_logs_parse_as_ok(tmp_path):
    """The clean runs on disk must still classify OK with sane equity."""
    if not REAL_LOGS:
        if pytest is not None:
            pytest.skip("no logs/gui_runs/*.log present")
        return

    reader = _reader(tmp_path)
    clean = 0
    for path in REAL_LOGS:
        raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if not any("=== RUN SUMMARY" in line for line in raw):
            continue
        summary = reader.summarize_run(
            _lines(*raw), {"exit_code": 0, "status": "ok",
                           "manually_stopped": False,
                           "started_at": "2026-08-04T00:00:00+00:00"})
        if summary["status"] != STATUS_OK:
            continue                      # covered by the fail-closed test
        clean += 1
        assert_true(summary["failed"] is False,
                    "%s must not be flagged failed" % path.name)
        assert_true(summary["equity_end"] != 0.0,
                    "%s: equity_end must not be the delta's zero: %r"
                    % (path.name, summary["equity_end"]))
        assert_true(summary["equity_start"] is not None
                    and summary["equity_end"] is not None,
                    "%s: a clean run must report both equity ends" % path.name)
        assert_true(summary["parser_warnings"] == [],
                    "%s: unexpected parser warnings: %r"
                    % (path.name, summary["parser_warnings"]))
    assert_true(clean > 0, "no clean real run was exercised")


def test_the_two_named_real_logs_are_present_and_clean(tmp_path):
    """Explicit coverage of the two logs named in the task."""
    named = ["20260804_040701.log", "20260804_042248.log"]
    available = {p.name: p for p in REAL_LOGS}
    missing = [n for n in named if n not in available]
    if missing:
        if pytest is not None:
            pytest.skip("named logs not present: %s" % missing)
        return

    reader = _reader(tmp_path)
    for name in named:
        raw = available[name].read_text(encoding="utf-8",
                                        errors="replace").splitlines()
        summary = reader.summarize_run(
            _lines(*raw), {"exit_code": 0, "status": "ok",
                           "started_at": "2026-08-04T00:00:00+00:00"})
        assert_true(summary["status"] == STATUS_OK,
                    "%s: expected OK, got %r" % (name, summary["status"]))
        assert_true(summary["equity_start"] == 96581.87
                    and summary["equity_end"] == 96581.87,
                    "%s: expected 96581.87 on both ends, got %r / %r"
                    % (name, summary["equity_start"], summary["equity_end"]))
        assert_true(summary["equity_delta"] == 0.0,
                    "%s: expected a 0.00 delta, got %r"
                    % (name, summary["equity_delta"]))


# =========================================================================
# 8. the change must not have opened a live-trading surface
# =========================================================================
def test_no_live_trading_surface_was_introduced():
    for module in ("gui_backend/status_reader.py", "gui_backend/controller.py",
                   "gui_backend/process_manager.py"):
        source = (ROOT / module).read_text(encoding="utf-8")
        for banned in ("GO_LIVE = True", "go_live=True", "paper=False",
                       "submit_alpaca_bracket_order", "submit_stop_loss_order",
                       "flatten_position_for_symbol", "stock_bot_daily"):
            assert_true(banned not in source,
                        "%s must never reference %r" % (module, banned))


def test_engine_files_are_not_imported_by_the_parser():
    source = (ROOT / "gui_backend" / "status_reader.py").read_text(encoding="utf-8")
    for banned in ("import stock_bot_daily", "from stock_bot_daily",
                   "import strategy", "import risk"):
        assert_true(banned not in source,
                    "the parser must not import %r" % banned)
