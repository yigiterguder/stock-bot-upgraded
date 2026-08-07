"""GUI v2 Phase 2A: Analytics & Live Readiness panel - frontend regression.

Static and executable checks over the real gui/ sources. The executable half
runs the real renderAnalytics from gui/app.js under a DOM stub (Node), so the
display invariants are asserted on rendered output rather than on source text.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import pytest
except ImportError:                                   # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


GUI = ROOT / "gui"
HTML = (GUI / "index.html").read_text(encoding="utf-8")
CSS = (GUI / "styles.css").read_text(encoding="utf-8")
JS = (GUI / "app.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def js_function(name):
    start = JS.index("function %s(" % name)
    depth, started = 0, False
    for pos in range(JS.index("{", start), len(JS)):
        if JS[pos] == "{":
            depth += 1
            started = True
        elif JS[pos] == "}":
            depth -= 1
            if started and depth == 0:
                return JS[start:pos + 1]
    raise AssertionError("could not extract %s" % name)


def js_handler(element_id):
    marker = '$("%s").addEventListener("click"' % element_id
    start = JS.index(marker)
    depth, started = 0, False
    for pos in range(JS.index("{", start + len(marker) - 1), len(JS)):
        if JS[pos] == "{":
            depth += 1
            started = True
        elif JS[pos] == "}":
            depth -= 1
            if started and depth == 0:
                return JS[start:pos + 1]
    raise AssertionError("could not extract the %s handler" % element_id)


# =========================================================================
# structure
# =========================================================================
def test_analytics_section_exists_with_the_required_title():
    """Stage 2B-1 split this into the authoritative panel + diagnostics.

    The old single "Analytics & Live Readiness" card conflated the current
    strategy with historical scopes, which is exactly the ambiguity the epoch
    exists to remove. Both sections must now be present and distinctly named.
    """
    assert_true("Current Strategy" in HTML,
                "the dashboard must carry a CURRENT STRATEGY section")
    assert_true('id="currentStrategyCard"' in HTML,
                "the current-strategy card must exist")
    assert_true("Historical Diagnostics" in HTML,
                "the dashboard must carry a HISTORICAL DIAGNOSTICS section")
    assert_true('id="analyticsCard"' in HTML, "the analytics card must exist")


def test_every_required_display_element_is_present():
    for element in ('id="analyticsVerdict"', 'id="progressLabel"',
                    'id="progressRemaining"', 'id="tileNetPnl"',
                    'id="tileExpectancy"', 'id="tileProfitFactor"',
                    'id="tileWinRate"', 'id="tileMaxDd"', 'id="tileMaxDdPct"',
                    'id="analyticsMeta"', 'id="failedGates"',
                    'id="passedGates"', 'id="analyticsFreshness"',
                    'id="analyticsAge"'):
        assert_true(element in HTML, "missing display element: %s" % element)


def test_refresh_analytics_control_exists_and_is_read_only():
    assert_true('id="btnRefreshAnalytics"' in HTML,
                "the Refresh Analytics control must exist")
    handler = js_handler("btnRefreshAnalytics")
    assert_true("get_analytics_status()" in handler,
                "refresh must call the read-only API: %s" % handler)
    for banned in ("run_pytest", "run_verifiers", "start_paper_run",
                   "test_authentication", "stop_run", "run_analysis",
                   "clear_output", "open_logs_folder"):
        assert_true(banned not in handler,
                    "Refresh Analytics must not call %r: %s" % (banned, handler))


# =========================================================================
# no live-trading / override surface
# =========================================================================
def test_no_go_live_or_override_control_exists():
    buttons = re.findall(r"<button[^>]*>(.*?)</button>", HTML, re.S)
    for label in buttons:
        low = re.sub(r"<[^>]+>", "", label).strip().lower()
        for banned in ("go live", "go-live", "override", "bypass", "unblock",
                       "force", "enable live", "approve"):
            assert_true(banned not in low,
                        "forbidden control %r (matched %r)"
                        % (label.strip(), banned))


def test_no_threshold_or_risk_editor_exists():
    inputs = re.findall(r"<input[^>]*>", HTML)
    for tag in inputs:
        kind = re.search(r'type="([^"]+)"', tag)
        kind = kind.group(1) if kind else "text"
        assert_true(kind in ("checkbox", "text"),
                    "unexpected input type %r: %s" % (kind, tag))
        ident = re.search(r'id="([^"]+)"', tag)
        ident = ident.group(1) if ident else ""
        assert_true(ident in ("autoScroll", "consoleFilter"),
                    "unexpected editable input %r - no threshold/risk editor "
                    "may exist: %s" % (ident, tag))
    for banned in ("min_trades_before_live", "max_backtest_dd_before_live",
                   "min_expectancy_r_before_live", "min_profit_factor_before_live",
                   "risk_per_trade ="):
        assert_true(banned not in JS,
                    "the frontend must never edit %r" % banned)


def test_frontend_never_hardcodes_readiness_thresholds():
    """100 / 1.25 / 0.1 / 8.0 must come from the payload, never from JS."""
    render = js_function("renderAnalytics")
    for literal in ("100", "1.25", "8.0", "0.1"):
        assert_true(("= " + literal) not in render,
                    "threshold %r must not be assigned in the frontend" % literal)
    for field in ("target_trades", "target_expectancy_r",
                  "target_profit_factor", "target_max_drawdown_pct"):
        assert_true("a." + field in render,
                    "%s must come from the backend payload: %s" % (field, render))


def test_verdict_is_never_computed_client_side():
    render = js_function("renderAnalytics")
    assert_true("a.verdict" in render,
                "the verdict must come from the backend: %s" % render)
    # No client-side comparison of a metric against a target to decide READY.
    for pattern in (r"expectancy_r\s*>=?\s*a\.target",
                    r"profit_factor\s*>=?\s*a\.target",
                    r"trades\s*>=\s*a\.target_trades"):
        assert_true(re.search(pattern, render) is None,
                    "readiness must not be derived client-side (%s)" % pattern)


# =========================================================================
# executable display invariants
# =========================================================================
DOM_STUB = r"""
function makeEl(id) {
  return {
    id: id, _children: [], textContent: "", className: "", innerHTML: "",
    checked: true, disabled: false, title: "", value: "", style: {},
    classList: { _s: new Set(), add: function (c) { this._s.add(c); },
                 remove: function (c) { this._s.delete(c); },
                 contains: function (c) { return this._s.has(c); } },
    get children() { return this._children; },
    get childNodes() { return this._children; },
    appendChild: function (n) {
      if (n && n.__frag) { for (var i = 0; i < n.nodes.length; i++) { this._children.push(n.nodes[i]); } }
      else { this._children.push(n); }
      return n;
    },
    removeChild: function (n) { var i = this._children.indexOf(n); if (i >= 0) { this._children.splice(i,1); } return n; },
    querySelector: function (sel) { if (!this._q) { this._q = {}; } if (!this._q[sel]) { this._q[sel] = makeEl(this.id + sel); } return this._q[sel]; },
    addEventListener: function () {}, scrollTop: 0, scrollHeight: 0
  };
}
var els = {};
global.document = {
  getElementById: function (id) { if (!els[id]) { els[id] = makeEl(id); } return els[id]; },
  createElement: function (t) { var e = makeEl("<" + t + ">"); e.tag = t; return e; },
  createDocumentFragment: function () { var n = []; return { __frag: true, nodes: n, appendChild: function (x) { n.push(x); return x; } }; },
  querySelector: function () { return makeEl("stub"); }
};
global.window = { addEventListener: function () {} };
global.setInterval = function () { return 0; };
global.clearInterval = function () {};

var HOOK = "\n;globalThis.__probe = {"
  + "renderAnalytics: renderAnalytics,"
  + "read: function () {"
  + "  var v = document.getElementById('analyticsVerdict');"
  + "  var meta = document.getElementById('analyticsMeta'); var rows = {};"
  + "  for (var i = 0; i < meta.children.length; i += 2) { rows[meta.children[i].textContent] = meta.children[i+1].textContent; }"
  + "  var safety = document.getElementById('strategySafety'); var safetyRows = {};"
  + "  for (var s = 0; s < safety.children.length; s += 2) { safetyRows[safety.children[s].textContent] = safety.children[s+1].textContent; }"
  + "  var tile = function (id) { return document.getElementById(id).querySelector('.tile__v').textContent; };"
  + "  var list = function (id) { var el = document.getElementById(id); var out = [];"
  + "    for (var j = 0; j < el.children.length; j++) { out.push(el.children[j].textContent); } return out; };"
  + "  return { verdictLabel: v.querySelector('.verdict__label').textContent,"
  + "           verdictClass: v.className,"
  + "           freshness: document.getElementById('analyticsFreshness').textContent,"
  + "           freshnessHidden: document.getElementById('analyticsFreshness').classList.contains('hidden'),"
  + "           progress: document.getElementById('progressLabel').textContent,"
  + "           remaining: document.getElementById('progressRemaining').textContent,"
  + "           netPnl: tile('tileNetPnl'), expectancy: tile('tileExpectancy'),"
  + "           pf: tile('tileProfitFactor'), winRate: tile('tileWinRate'),"
  + "           maxDd: tile('tileMaxDd'), maxDdPct: tile('tileMaxDdPct'),"
  + "           meta: rows, failed: list('failedGates'), passed: list('passedGates'),"
  + "           failedCount: document.getElementById('gatesCount').textContent,"
  + "           passedCount: document.getElementById('passedGatesCount').textContent,"
  // ---- CURRENT STRATEGY panel (Stage 2B-1) ----
  + "           epochName: document.getElementById('epochName').textContent,"
  + "           epochSince: document.getElementById('epochSince').textContent,"
  + "           epochBodyHidden: document.getElementById('epochBody').classList.contains('hidden'),"
  + "           epochUnavailableHidden: document.getElementById('epochUnavailable').classList.contains('hidden'),"
  + "           epochUnavailableText: document.getElementById('epochUnavailable').textContent,"
  + "           epochScopePill: document.getElementById('epochScopePill').textContent,"
  + "           epochVerdictLabel: document.getElementById('epochVerdict').querySelector('.verdict__label').textContent,"
  + "           epochVerdictClass: document.getElementById('epochVerdict').className,"
  + "           epochProgress: document.getElementById('epochProgressLabel').textContent,"
  + "           epochRemaining: document.getElementById('epochProgressRemaining').textContent,"
  + "           epochBarWidth: document.getElementById('epochProgressBar').style.width,"
  + "           epochTrades: tile('tileEpochTrades'), epochA: tile('tileEpochA'),"
  + "           epochB: tile('tileEpochB'), epochUnknownRank: tile('tileEpochUnknownRank'),"
  + "           epochExpectancy: tile('tileEpochExpectancy'), epochPf: tile('tileEpochProfitFactor'),"
  + "           epochWinRate: tile('tileEpochWinRate'), epochMaxDdPct: tile('tileEpochMaxDdPct'),"
  + "           epochLossStreak: tile('tileEpochLossStreak'),"
  + "           safety: safetyRows, epochWarnings: document.getElementById('epochWarnings').textContent,"
  + "           epochWarningsHidden: document.getElementById('epochWarnings').classList.contains('hidden') };"
  + "}, reset: function () {"
  + "  document.getElementById('failedGates')._children.length = 0;"
  + "  document.getElementById('passedGates')._children.length = 0;"
  + "  document.getElementById('strategySafety')._children.length = 0;"
  + "  document.getElementById('analyticsMeta')._children.length = 0; }"
  + "};\n";

var fs = require("fs");
var APP = fs.readFileSync(process.argv[2], "utf8");
var patched = APP.replace(/\}\)\(\);\s*$/, HOOK + "})();\n");
if (patched === APP) { throw new Error("could not inject probe hook"); }
eval(patched);
var probe = globalThis.__probe;
var payloads = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
var out = [];
for (var i = 0; i < payloads.length; i++) {
  probe.reset();
  probe.renderAnalytics(payloads[i]);
  out.push(probe.read());
}
process.stdout.write(JSON.stringify(out));
"""


def render(payloads, tmp_path):
    if NODE is None:
        if pytest is not None:
            pytest.skip("node is not installed; the executable panel probe needs it")
        return None
    runner = Path(tmp_path) / "runner.js"
    data = Path(tmp_path) / "payloads.json"
    runner.write_text(DOM_STUB, encoding="utf-8")
    data.write_text(json.dumps(payloads), encoding="utf-8")
    # Node writes UTF-8. Without an explicit encoding this decodes with the
    # platform default (cp1252 on Windows) and mangles any non-ASCII glyph the
    # panel renders, e.g. the em-dash placeholder.
    done = subprocess.run([NODE, str(runner), str(GUI / "app.js"), str(data)],
                          capture_output=True, text=True, timeout=120,
                          encoding="utf-8", cwd=str(tmp_path))
    assert_true(done.returncode == 0,
                "probe failed:\n%s\n%s" % (done.stdout[-2000:], done.stderr[-2000:]))
    return json.loads(done.stdout)


BLOCKED = {
    "status": "OK", "verdict": "LIVE_BLOCKED",
    "generated_at": "2026-08-03T19:30:06+00:00", "age_seconds": 7200.0,
    "is_stale": False, "stale_after_hours": 48.0, "scope": "canonical",
    "trades": 14, "r_eligible_trades": 14, "excluded_trades": 5,
    "target_trades": 100, "remaining_trades": 86, "wins": 4, "losses": 15,
    "win_rate": 0.071429, "expectancy_r": -0.931668, "profit_factor": 0.147462,
    "max_drawdown_pct": 24.629988, "max_consecutive_losses": 13,
    "net_pnl": -1321.43, "net_pnl_scope": "full_history",
    "max_drawdown": 2754.31, "max_drawdown_scope": "full_history",
    "target_expectancy_r": 0.1, "target_profit_factor": 1.25,
    "target_max_drawdown_pct": 8.0, "target_max_consecutive_losses": 5,
    "failed_gates": ["trades=14 < required 100",
                     "expectancy_r=-0.931668 < required 0.1"],
    "failed_gates_available": True, "passed_gates": [],
    "passed_gates_available": False, "warnings": [],
    "source_files": ["reports/live_readiness.json"],
}


def variant(**overrides):
    payload = dict(BLOCKED)
    payload.update(overrides)
    return payload


def test_live_blocked_is_prominent(tmp_path):
    out = render([BLOCKED], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["verdictLabel"] == "LIVE BLOCKED", repr(r["verdictLabel"]))
    assert_true("verdict--blocked" in r["verdictClass"], repr(r["verdictClass"]))

    # The verdict must be the largest text in the panel and styled as a failure.
    label = re.search(r"\.verdict__label\s*\{([^}]*)\}", CSS).group(1)
    size = float(re.search(r"font-size:\s*([0-9.]+)px", label).group(1))
    tile_v = re.search(r"\.tile__v\s*\{([^}]*)\}", CSS).group(1)
    tile_size = float(re.search(r"font-size:\s*([0-9.]+)px", tile_v).group(1))
    assert_true(size > tile_size,
                "the verdict (%spx) must dominate the metric tiles (%spx)"
                % (size, tile_size))
    blocked = re.search(r"\.verdict--blocked\s*\{([^}]*)\}", CSS).group(1)
    assert_true("--red" in blocked, "LIVE BLOCKED must be red: %r" % blocked)


def test_stale_report_shows_values_but_is_marked_stale(tmp_path):
    out = render([variant(is_stale=True, status="STALE")], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["verdictLabel"] == "REPORT STALE", repr(r["verdictLabel"]))
    assert_true(r["freshnessHidden"] is False and "STALE" in r["freshness"],
                "the stale marker must be visible: %r" % r["freshness"])
    # Historical values stay visible.
    assert_true(r["expectancy"] == "-0.9317", repr(r["expectancy"]))
    assert_true(r["meta"]["report status"] == "STALE", repr(r["meta"]))


def test_missing_report_renders_unavailable_and_blocked(tmp_path):
    empty = {k: (None if k not in ("failed_gates", "passed_gates", "warnings",
                                   "source_files") else [])
             for k in BLOCKED}
    empty["status"] = "MISSING"
    empty["verdict"] = "UNKNOWN"
    empty["failed_gates_available"] = False
    empty["passed_gates_available"] = False
    out = render([empty], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["verdictLabel"] == "REPORT UNAVAILABLE", repr(r["verdictLabel"]))
    assert_true("verdict--unavailable" in r["verdictClass"], repr(r))
    for field in ("netPnl", "expectancy", "pf", "winRate", "maxDd", "maxDdPct"):
        assert_true(r[field] == "UNKNOWN",
                    "%s must render UNKNOWN, got %r" % (field, r[field]))
    assert_true("UNKNOWN" in r["progress"], repr(r["progress"]))


def test_unknown_zero_and_none_are_distinct(tmp_path):
    zeroed = variant(expectancy_r=0.0, profit_factor=0.0, net_pnl=0.0,
                     win_rate=0.0, max_drawdown=0.0, max_drawdown_pct=0.0)
    missing = variant(expectancy_r=None, profit_factor=None, net_pnl=None,
                      win_rate=None, max_drawdown=None, max_drawdown_pct=None)
    out = render([zeroed, missing], tmp_path)
    if out is None:
        return
    z, m = out

    assert_true(z["expectancy"] == "0.0000", "zero must show as zero: %r" % z)
    assert_true(z["netPnl"] == "$0.00", repr(z["netPnl"]))
    assert_true(z["winRate"] == "0.0%", repr(z["winRate"]))
    assert_true(z["maxDdPct"] == "0.00%", repr(z["maxDdPct"]))

    for field in ("expectancy", "netPnl", "winRate", "maxDd", "maxDdPct", "pf"):
        assert_true(m[field] == "UNKNOWN",
                    "%s must be UNKNOWN when absent, got %r" % (field, m[field]))
        assert_true(m[field] != z[field],
                    "UNKNOWN and zero must differ for %s" % field)
        assert_true(m[field] != "NONE" and m[field] != "none",
                    "%s must not render NONE" % field)


def test_failed_gates_are_displayed(tmp_path):
    out = render([BLOCKED], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(len(r["failed"]) == 2, repr(r["failed"]))
    assert_true("trades=14 < required 100" in r["failed"][0], repr(r["failed"]))
    assert_true(r["failedCount"] == "2", repr(r["failedCount"]))


def test_missing_failed_gate_data_never_renders_all_passed(tmp_path):
    out = render([variant(failed_gates=[], failed_gates_available=False)],
                 tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["failedCount"] == "UNKNOWN",
                "an unreported gate list must be UNKNOWN: %r" % r["failedCount"])
    joined = " ".join(r["failed"]).lower()
    assert_true("unknown" in joined, repr(r["failed"]))
    for banned in ("all passed", "all gates passed", "none failed"):
        assert_true(banned not in joined,
                    "must never imply everything passed: %r" % r["failed"])


def test_passed_gates_are_never_claimed(tmp_path):
    out = render([BLOCKED], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["passedCount"] == "UNKNOWN",
                "the report does not enumerate passed gates: %r" % r["passedCount"])


def test_ready_verdict_reads_as_review_not_go_live(tmp_path):
    out = render([variant(verdict="READY_FOR_REVIEW", failed_gates=[],
                          failed_gates_available=True)], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["verdictLabel"] == "READY FOR HUMAN REVIEW",
                repr(r["verdictLabel"]))
    assert_true("GO LIVE" not in r["verdictLabel"].upper(), repr(r))


def test_freshness_unknown_is_not_presented_as_fresh(tmp_path):
    out = render([variant(is_stale=None, age_seconds=None, generated_at=None,
                          status="UNKNOWN")], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["freshnessHidden"] is False, "freshness must be marked: %r" % r)
    assert_true("UNKNOWN" in r["freshness"], repr(r["freshness"]))
    assert_true(r["meta"]["generated at"] == "UNKNOWN", repr(r["meta"]))


def test_targets_are_rendered_from_the_payload(tmp_path):
    out = render([BLOCKED], tmp_path)
    if out is None:
        return
    meta = out[0]["meta"]
    assert_true(meta["target trades"] == "100", repr(meta))
    assert_true(meta["target expectancy R"] == "0.10", repr(meta))
    assert_true(meta["target profit factor"] == "1.25", repr(meta))
    assert_true(meta["max drawdown limit"] == "8.00%", repr(meta))
    assert_true("14 / 100" in out[0]["progress"], repr(out[0]["progress"]))
    assert_true("86" in out[0]["remaining"], repr(out[0]["remaining"]))


def test_unknown_targets_render_unknown_not_a_default(tmp_path):
    out = render([variant(target_trades=None, target_expectancy_r=None,
                          target_profit_factor=None,
                          target_max_drawdown_pct=None,
                          remaining_trades=None)], tmp_path)
    if out is None:
        return
    meta = out[0]["meta"]
    for row in ("target trades", "target expectancy R", "target profit factor",
                "max drawdown limit"):
        assert_true(meta[row] == "UNKNOWN",
                    "%s must be UNKNOWN, got %r" % (row, meta[row]))


def test_pnl_and_drawdown_carry_their_scope(tmp_path):
    out = render([BLOCKED], tmp_path)
    if out is None:
        return
    assert_true(out[0]["meta"]["pnl / drawdown scope"] == "full_history",
                "the dollar scope must be stated: %r" % out[0]["meta"])


# =========================================================================
# wiring / no regressions
# =========================================================================
def test_analytics_is_folded_into_the_existing_poll_cycle():
    poll = js_function("poll")
    assert_true("get_analytics_status()" in poll,
                "the analytics read must ride the existing poll: %s" % poll)


def test_polling_still_creates_exactly_one_timer():
    intervals = re.findall(r"setInterval\s*\(", JS)
    assert_true(len(intervals) == 1,
                "exactly one setInterval permitted, found %d" % len(intervals))
    assert_true(re.search(r"POLL_INTERVAL_MS\s*=\s*750", JS),
                "the polling interval must remain 750 ms")
    assert_true("setTimeout" not in JS, "no additional timer may be introduced")


def test_existing_api_methods_remain_compatible():
    from gui_backend.controller import DesktopApi
    for name in ("get_status", "get_last_run", "read_output", "start_paper_run",
                 "stop_run", "test_authentication", "run_pytest",
                 "run_verifiers", "open_logs_folder", "clear_output",
                 "get_analytics_status"):
        assert_true(hasattr(DesktopApi, name),
                    "DesktopApi lost %s" % name)
    exposed = {n for n in dir(DesktopApi) if not n.startswith("_")}
    called = set(re.findall(r"(?:await\s+)?a(?:pi\(\))?\.(\w+)\(", JS))
    unknown = called - exposed
    assert_true(not unknown,
                "frontend calls unknown backend methods: %s" % sorted(unknown))


def test_run_paper_bot_safety_is_unchanged():
    busy = js_function("setBusy")
    assert_true("!launchAllowed" in busy and '$("btnRun").disabled' in busy,
                "the Run gate must be unchanged: %s" % busy)
    header = js_function("renderHeader")
    assert_true("launch.allowed === true" in header,
                "the Run button must still mirror the backend gate")
    handler = js_handler("btnRun")
    assert_true("start_paper_run()" in handler and "confirmDialog" in handler,
                "the Run flow must be unchanged")


def test_no_external_resource_is_introduced():
    for source, name in ((HTML, "index.html"), (CSS, "styles.css"),
                         (JS, "app.js")):
        for banned in ("http://", "https://", "//cdn", "cdnjs", "unpkg",
                       "googleapis", "jsdelivr", "@import url(", "fonts.google"):
            assert_true(banned not in source,
                        "%s must not reference %r" % (name, banned))
    for banned in ("fetch(", "XMLHttpRequest", "WebSocket", "EventSource"):
        assert_true(banned not in JS, "app.js must not use %r" % banned)


def test_analytics_never_triggers_a_write_or_run_from_the_frontend():
    render_fn = js_function("renderAnalytics")
    for banned in ("run_analysis", "run_pytest", "run_verifiers",
                   "start_paper_run", "clear_output", "stop_run"):
        assert_true(banned not in render_fn,
                    "rendering must not trigger %r" % banned)


# =========================================================================
# Stage 2B-1: CURRENT STRATEGY is the authoritative panel
# =========================================================================
EPOCH_EMPTY = {
    "strategy_epoch_id": "A_PLUS_B_PAPER_V1",
    "strategy_epoch_display": "A+B PAPER V1",
    "strategy_epoch_since_utc": "2026-08-06T22:18:52+00:00",
    "trades": 0, "r_eligible_trades": 0,
    "target_r_eligible_trades": 100, "remaining_r_eligible_trades": 100,
    "a_trades": 0, "a_r_eligible_trades": 0,
    "b_trades": 0, "b_r_eligible_trades": 0,
    "unknown_rank_trades": 0,
    "expectancy_r": None, "profit_factor": None, "win_rate": None,
    "max_drawdown_pct": None, "max_consecutive_losses": 0,
    "meets_trade_target": False, "data_quality_failures": [],
}

STRATEGY_SUMMARY = {
    "mode": "paper", "go_live": False,
    "b_tier_trade_enabled": True, "b_tier_size_mult": 0.25,
    "risk_per_trade": 0.005,
    "a_effective_risk_pct": 0.5, "b_effective_risk_pct": 0.125,
    "sl_atr_mult": 1.5, "tp_atr_mult": 2.0,
    "strategy_epoch_id": "A_PLUS_B_PAPER_V1",
    "strategy_epoch_since_utc": "2026-08-06T22:18:52Z",
}

PLACEHOLDER = "—"


def epoch_variant(**overrides):
    """The CURRENT payload shape: canonical diagnostics + authoritative epoch."""
    payload = variant(
        authoritative_scope="current_strategy_epoch",
        epoch_available=True,
        epoch_status="OK",
        epoch=dict(EPOCH_EMPTY),
        strategy_summary=dict(STRATEGY_SUMMARY),
        full_history_trades=19,
        full_history_r_eligible_trades=18,
    )
    payload.update(overrides)
    return payload


def test_epoch_progress_is_zero_of_one_hundred(tmp_path):
    out = render([epoch_variant()], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true("0 / 100" in r["epochProgress"],
                "the current strategy must read 0 / 100: %r" % r["epochProgress"])
    assert_true("100" in r["epochRemaining"],
                "remaining must be shown: %r" % r["epochRemaining"])
    assert_true(r["epochBarWidth"] == "0%",
                "an empty epoch must show an empty bar: %r" % r["epochBarWidth"])


def test_canonical_fourteen_is_never_the_primary_progress(tmp_path):
    out = render([epoch_variant()], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true("14" not in r["epochProgress"],
                "canonical 14 must never appear as current progress: %r"
                % r["epochProgress"])
    assert_true("86" not in r["epochRemaining"],
                "the canonical remainder must not be the epoch remainder: %r"
                % r["epochRemaining"])
    # The canonical figures remain available, explicitly labelled.
    assert_true("canonical" in r["progress"].lower(),
                "the diagnostic bar must be labelled canonical: %r" % r["progress"])
    assert_true("14" in r["progress"],
                "canonical history must still be visible: %r" % r["progress"])


def test_undefined_epoch_metrics_render_a_placeholder_not_zero(tmp_path):
    out = render([epoch_variant()], tmp_path)
    if out is None:
        return
    r = out[0]
    for key in ("epochExpectancy", "epochPf", "epochWinRate", "epochMaxDdPct"):
        value = r[key]
        assert_true(value == PLACEHOLDER,
                    "%s must render the placeholder, got %r" % (key, value))
        assert_true("0.00" not in value and value != "0",
                    "%s must never render undefined as zero: %r" % (key, value))


def test_zero_loss_streak_is_a_real_zero(tmp_path):
    out = render([epoch_variant()], tmp_path)
    if out is None:
        return
    assert_true(out[0]["epochLossStreak"] == "0",
                "an empty-sequence loss streak is a defined 0: %r"
                % out[0]["epochLossStreak"])


def test_defined_epoch_metrics_render_their_values(tmp_path):
    populated = dict(EPOCH_EMPTY)
    populated.update({
        "trades": 12, "r_eligible_trades": 11, "remaining_r_eligible_trades": 89,
        "a_trades": 7, "a_r_eligible_trades": 7,
        "b_trades": 4, "b_r_eligible_trades": 3,
        "unknown_rank_trades": 1,
        "expectancy_r": 0.2345, "profit_factor": 1.5, "win_rate": 0.5,
        "max_drawdown_pct": 3.25, "max_consecutive_losses": 2,
    })
    out = render([epoch_variant(epoch=populated)], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true("11 / 100" in r["epochProgress"], repr(r["epochProgress"]))
    assert_true("89" in r["epochRemaining"], repr(r["epochRemaining"]))
    assert_true(r["epochExpectancy"] == "0.2345", repr(r["epochExpectancy"]))
    assert_true(r["epochPf"] == "1.5000", repr(r["epochPf"]))
    assert_true(r["epochWinRate"] == "50.0%", repr(r["epochWinRate"]))
    assert_true(r["epochMaxDdPct"] == "3.25%", repr(r["epochMaxDdPct"]))
    assert_true(r["epochLossStreak"] == "2", repr(r["epochLossStreak"]))


def test_rank_counts_are_displayed_separately(tmp_path):
    populated = dict(EPOCH_EMPTY)
    populated.update({"trades": 6, "r_eligible_trades": 5,
                      "a_trades": 4, "a_r_eligible_trades": 4,
                      "b_trades": 1, "b_r_eligible_trades": 1,
                      "unknown_rank_trades": 1})
    out = render([epoch_variant(epoch=populated)], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["epochA"] == "4 / 4", "A-tier counts: %r" % r["epochA"])
    assert_true(r["epochB"] == "1 / 1", "B-tier counts: %r" % r["epochB"])
    assert_true(r["epochUnknownRank"] == "1",
                "UNKNOWN-rank count must be separate: %r" % r["epochUnknownRank"])
    assert_true("6 closed" in r["epochTrades"] and "5 R-eligible" in r["epochTrades"],
                "epoch totals: %r" % r["epochTrades"])


def test_strategy_epoch_id_is_surfaced(tmp_path):
    out = render([epoch_variant()], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["epochName"] == "A+B PAPER V1",
                "the epoch must be named: %r" % r["epochName"])
    assert_true("2026-08-06" in r["epochSince"],
                "the activation time must be shown: %r" % r["epochSince"])
    assert_true(r["safety"].get("strategy epoch") == "A_PLUS_B_PAPER_V1",
                "the raw epoch id must be surfaced: %r" % r["safety"])


def test_paper_safety_summary_is_surfaced(tmp_path):
    out = render([epoch_variant()], tmp_path)
    if out is None:
        return
    s = out[0]["safety"]
    assert_true(s.get("mode") == "PAPER", "mode: %r" % s)
    assert_true(s.get("GO_LIVE") == "OFF", "GO_LIVE: %r" % s)
    assert_true(s.get("B-tier execution") == "ENABLED", "B-tier: %r" % s)
    assert_true(s.get("B-tier size multiplier") == "0.25x", "mult: %r" % s)
    assert_true(s.get("stop") == "1.5 ATR", "stop: %r" % s)
    assert_true(s.get("take profit") == "2 ATR", "tp: %r" % s)
    assert_true(s.get("epoch activation UTC") == "2026-08-06T22:18:52Z", repr(s))


def test_effective_per_tier_risk_is_rendered(tmp_path):
    out = render([epoch_variant()], tmp_path)
    if out is None:
        return
    s = out[0]["safety"]
    assert_true(s.get("A effective risk") == "0.500%",
                "A risk must read 0.50 percent: %r" % s.get("A effective risk"))
    assert_true(s.get("B effective risk") == "0.125%",
                "B risk must read 0.125 percent: %r" % s.get("B effective risk"))


def test_unknown_safety_values_never_render_a_safe_default(tmp_path):
    blanked = {k: None for k in STRATEGY_SUMMARY}
    out = render([epoch_variant(strategy_summary=blanked)], tmp_path)
    if out is None:
        return
    s = out[0]["safety"]
    for key in ("mode", "GO_LIVE", "B-tier execution", "A effective risk",
                "B effective risk", "stop", "take profit"):
        assert_true(s.get(key) == "UNKNOWN",
                    "%s must be UNKNOWN when unreadable, got %r" % (key, s.get(key)))


def test_missing_epoch_block_renders_not_generated(tmp_path):
    out = render([epoch_variant(epoch=None, epoch_available=False,
                                epoch_status="NOT_GENERATED",
                                authoritative_scope=None)], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["epochBodyHidden"] is True,
                "no epoch numbers may be shown without an epoch block")
    assert_true(r["epochUnavailableHidden"] is False, "the notice must be visible")
    assert_true("NOT YET GENERATED" in r["epochUnavailableText"].upper(),
                "the notice must say the data is not generated: %r"
                % r["epochUnavailableText"])
    assert_true("14" not in r["epochProgress"] and "14" not in r["epochName"],
                "canonical values must not leak into the current-strategy panel")


def test_malformed_epoch_renders_readiness_unknown(tmp_path):
    out = render([epoch_variant(epoch=None, epoch_available=False,
                                epoch_status="MALFORMED")], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["epochBodyHidden"] is True, "malformed epoch must show no numbers")
    assert_true("UNKNOWN" in r["epochUnavailableText"].upper(),
                "malformed epoch must read UNKNOWN: %r" % r["epochUnavailableText"])
    assert_true(r["epochScopePill"] == "READINESS UNKNOWN", repr(r["epochScopePill"]))


def test_old_payload_never_becomes_fourteen_of_one_hundred(tmp_path):
    """The exact regression this panel exists to prevent."""
    out = render([variant()], tmp_path)          # no epoch keys at all
    if out is None:
        return
    r = out[0]
    assert_true(r["epochBodyHidden"] is True,
                "a pre-epoch payload must not populate the current-strategy panel")
    assert_true("14 / 100" not in r["epochProgress"],
                "canonical 14/100 must never appear as current progress: %r"
                % r["epochProgress"])


def test_epoch_panel_stays_blocked_when_the_report_is_unusable(tmp_path):
    for status in ("MISSING", "MALFORMED"):
        out = render([epoch_variant(status=status)], tmp_path)
        if out is None:
            return
        assert_true(out[0]["epochVerdictLabel"] == "REPORT UNAVAILABLE",
                    "status=%s must read unavailable: %r"
                    % (status, out[0]["epochVerdictLabel"]))


def test_stale_report_marks_the_epoch_panel_stale(tmp_path):
    out = render([epoch_variant(is_stale=True, status="STALE")], tmp_path)
    if out is None:
        return
    assert_true(out[0]["epochVerdictLabel"] == "REPORT STALE",
                repr(out[0]["epochVerdictLabel"]))


def test_epoch_ready_is_review_only_and_never_go_live(tmp_path):
    out = render([epoch_variant(verdict="READY_FOR_REVIEW")], tmp_path)
    if out is None:
        return
    label = out[0]["epochVerdictLabel"].upper()
    assert_true("GO LIVE" not in label and "GO_LIVE" not in label,
                "the panel must never present GO LIVE: %r" % label)
    assert_true("REVIEW" in label, "a cleared report means review only: %r" % label)


def test_epoch_data_quality_warnings_are_surfaced(tmp_path):
    out = render([epoch_variant(
        warnings=["EPOCH: A (1) + B (0) + UNKNOWN (0) does not equal epoch trades (2)"]
    )], tmp_path)
    if out is None:
        return
    r = out[0]
    assert_true(r["epochWarningsHidden"] is False, "epoch warnings must be visible")
    assert_true("EPOCH" in r["epochWarnings"], repr(r["epochWarnings"]))


def test_current_strategy_card_precedes_historical_diagnostics():
    """Hierarchy: the authoritative panel must come first in the document."""
    assert_true(HTML.index('id="currentStrategyCard"') < HTML.index('id="analyticsCard"'),
                "CURRENT STRATEGY must appear before HISTORICAL DIAGNOSTICS")


def test_historical_metrics_are_labelled_diagnostic():
    assert_true("DIAGNOSTIC ONLY" in HTML,
                "the historical card must be labelled as diagnostic")
    assert_true("not current-strategy progress" in HTML,
                "the canonical section must disclaim current-strategy progress")


def test_current_strategy_panel_introduces_no_live_control():
    """The new panel must add no capability - it is presentation only."""
    strategy_fn = js_function("renderCurrentStrategy")
    for banned in ("run_analysis", "run_pytest", "run_verifiers", "start_paper_run",
                   "stop_run", "go_live", "enable_live", "set_config"):
        assert_true(banned not in strategy_fn,
                    "the current-strategy panel must not reference %r" % banned)
    safety_fn = js_function("renderStrategySafety")
    for banned in ("<input", "<button", "addEventListener", "set_config"):
        assert_true(banned not in safety_fn,
                    "the safety summary must be read-only, found %r" % banned)


def test_frontend_never_hardcodes_epoch_values():
    """Every epoch number must come from the payload, not the UI."""
    strategy_fn = js_function("renderCurrentStrategy")
    for banned in ("A_PLUS_B_PAPER_V1", "0.005", "0.25", "100 "):
        assert_true(banned not in strategy_fn,
                    "renderCurrentStrategy must not hardcode %r" % banned)
    safety_fn = js_function("renderStrategySafety")
    for banned in ("A_PLUS_B_PAPER_V1", "0.50%", "0.125%", "0.005", "1.5 ATR"):
        assert_true(banned not in safety_fn,
                    "renderStrategySafety must not hardcode %r" % banned)
