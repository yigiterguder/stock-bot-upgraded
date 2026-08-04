"""Executable regression tests for the configuration panel's data flow.

These do not inspect gui/app.js as text - they EXECUTE the real
renderConfig/symbolsFor/maybeRenderConfig from gui/app.js under a minimal DOM
stub and assert on the rendered rows. That is what catches a data-flow defect
(wrong argument, wrong schema, stale cache) rather than a wording change.

BACKGROUND - the defect these tests pin
    The dashboard showed:

        config status:    OK
        trade symbols:    none
        watch symbols:    none
        disabled symbols: none

    while the project configuration declares 6 trade symbols and 1 watch
    symbol. The backend payload was verified first and is reproduced verbatim
    below as DEGRADED_CONFIG: bot_config resolves strategy_config.json through
    a CWD-RELATIVE path, so when the panel process runs with any other working
    directory the file is not found, bot_config falls back to built-in
    defaults, and read_config() reports ok=True / status=OK with an entirely
    EMPTY symbol universe.

    The frontend was rendering that payload faithfully. What it must not do is
    present an unverifiable empty universe as a confident "none": a universe
    with no trade, no watch and no disabled symbols is not a configuration this
    bot can operate under, and is indistinguishable from a failed config load.
    It now renders UNKNOWN and is marked CONFIG DEGRADED.

    The underlying backend path resolution is NOT fixed here - that is a
    backend/packaging change outside this task's allowed files.
"""

from __future__ import annotations

import json
import os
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


APP_JS = ROOT / "gui" / "app.js"
NODE = shutil.which("node")


# ---- payloads -------------------------------------------------------------
VALID_CONFIG = {
    "ok": True, "status": "OK", "error": None, "error_type": None,
    "trading_mode": "paper", "go_live": False, "b_tier_enabled": False,
    "risk_per_trade": 0.005, "max_portfolio_slots": 2,
    "data_source": "alpaca", "pending_age_limit_hours": 6,
    "strategy_version": "STOCK_1H_V1", "symbols_verified": True,
    "symbols": {
        "trade": ["AAPL", "AMZN", "META", "MSFT", "NVDA", "TSLA"],
        "watch": ["GOOGL"],
        "disabled": [],
    },
}

UNREADABLE_CONFIG = {
    "ok": False, "status": "UNREADABLE",
    "error": "ImportError: no module named bot_config",
    "error_type": "ImportError", "trading_mode": "UNKNOWN",
    "go_live": "UNKNOWN", "b_tier_enabled": "UNKNOWN",
    "risk_per_trade": "UNKNOWN", "max_portfolio_slots": "UNKNOWN",
    "data_source": "UNKNOWN", "pending_age_limit_hours": "UNKNOWN",
    "strategy_version": "UNKNOWN", "symbols_verified": False,
    "symbols": {"trade": [], "watch": [], "disabled": []},
}

# Verbatim reproduction of the payload the packaged panel produces when
# strategy_config.json cannot be found from its working directory.
DEGRADED_CONFIG = {
    "ok": True, "status": "OK", "error": None, "error_type": None,
    "trading_mode": "paper", "go_live": False, "b_tier_enabled": False,
    "risk_per_trade": 0.005, "max_portfolio_slots": 2,
    "data_source": "alpaca", "pending_age_limit_hours": 6,
    "strategy_version": "STOCK_1H_V1", "symbols_verified": True,
    "symbols": {"trade": [], "watch": [], "disabled": []},
}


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
    removeChild: function (n) { var i = this._children.indexOf(n); if (i >= 0) { this._children.splice(i, 1); } return n; },
    querySelector: function () { return makeEl("stub"); },
    addEventListener: function () {}, scrollTop: 0, scrollHeight: 0
  };
}
var els = {};
global.document = {
  getElementById: function (id) { if (!els[id]) { els[id] = makeEl(id); } return els[id]; },
  createElement: function (t) { var e = makeEl("<" + t + ">"); e.tag = t; return e; },
  createDocumentFragment: function () { var nodes = []; return { __frag: true, nodes: nodes, appendChild: function (n) { nodes.push(n); return n; } }; },
  querySelector: function () { return makeEl("stub"); }
};
global.window = { addEventListener: function () {} };
global.setInterval = function () { return 0; };
global.clearInterval = function () {};

var HOOK = "\n;globalThis.__probe = {"
  + "renderConfig: renderConfig,"
  + "maybeRenderConfig: maybeRenderConfig,"
  + "rows: function () { var dl = document.getElementById('config'); var o = {};"
  + " for (var i = 0; i < dl.children.length; i += 2) { o[dl.children[i].textContent] = dl.children[i+1].textContent; } return o; },"
  + "pill: function () { var p = document.getElementById('configStatus');"
  + " return { hidden: p.classList.contains('hidden'), text: p.textContent }; },"
  + "reset: function () { document.getElementById('config')._children.length = 0; }"
  + "};\n";

var fs = require("fs");
var APP = fs.readFileSync(process.argv[2], "utf8");
var patched = APP.replace(/\}\)\(\);\s*$/, HOOK + "})();\n");
if (patched === APP) { throw new Error("could not inject the probe hook"); }
eval(patched);
var probe = globalThis.__probe;
var script = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

var out = [];
for (var i = 0; i < script.length; i++) {
  var step = script[i];
  if (step.action === "reset") { probe.reset(); continue; }
  if (step.action === "render") { probe.renderConfig(step.config); }
  if (step.action === "poll") { probe.maybeRenderConfig(step.config); }
  out.push({ step: i, action: step.action, rows: probe.rows(), pill: probe.pill() });
}
process.stdout.write(JSON.stringify(out));
"""


def _run(script, tmp_path):
    """Execute the real app.js config logic through a scripted sequence."""
    if NODE is None:
        if pytest is not None:
            pytest.skip("node is not installed; the executable GUI probe needs it")
        return None
    runner = Path(tmp_path) / "runner.js"
    payload = Path(tmp_path) / "script.json"
    runner.write_text(DOM_STUB, encoding="utf-8")
    payload.write_text(json.dumps(script), encoding="utf-8")
    completed = subprocess.run(
        [NODE, str(runner), str(APP_JS), str(payload)],
        capture_output=True, text=True, timeout=120, cwd=str(tmp_path))
    assert_true(completed.returncode == 0,
                "the probe failed:\n%s\n%s"
                % (completed.stdout[-2000:], completed.stderr[-2000:]))
    return json.loads(completed.stdout)


# =========================================================================
# the required regression
# =========================================================================
def test_valid_config_renders_the_real_symbol_universe(tmp_path):
    """The exact expectation from the defect report."""
    result = _run([{"action": "render", "config": VALID_CONFIG}], tmp_path)
    if result is None:
        return
    rows = result[0]["rows"]

    assert_true(rows["trade symbols"] == "AAPL, AMZN, META, MSFT, NVDA, TSLA",
                "trade symbols: %r" % rows["trade symbols"])
    assert_true(rows["watch symbols"] == "GOOGL",
                "watch symbols: %r" % rows["watch symbols"])
    assert_true(rows["disabled symbols"] == "none",
                "a genuinely empty list inside a populated universe is none: %r"
                % rows["disabled symbols"])
    assert_true(rows["config status"] == "OK",
                "config status: %r" % rows["config status"])
    assert_true(result[0]["pill"]["hidden"] is True,
                "a healthy config shows no alert pill: %r" % result[0]["pill"])


def test_valid_config_renders_identically_through_the_poll_path(tmp_path):
    """Refresh Status and the poll loop must agree on the same object."""
    result = _run([{"action": "poll", "config": VALID_CONFIG}], tmp_path)
    if result is None:
        return
    rows = result[0]["rows"]
    assert_true(rows["trade symbols"] == "AAPL, AMZN, META, MSFT, NVDA, TSLA",
                "the poll path must render the same symbols: %r" % rows)
    assert_true(rows["watch symbols"] == "GOOGL", repr(rows))
    assert_true(rows["disabled symbols"] == "none", repr(rows))


def test_recovery_from_an_unreadable_payload_to_the_valid_one(tmp_path):
    """A transient unreadable config must recover on a later poll."""
    result = _run([
        {"action": "poll", "config": UNREADABLE_CONFIG},
        {"action": "poll", "config": VALID_CONFIG},
    ], tmp_path)
    if result is None:
        return

    first, second = result[0]["rows"], result[1]["rows"]
    for group in ("trade symbols", "watch symbols", "disabled symbols"):
        assert_true(first[group] == "UNKNOWN",
                    "unreadable config must render %s as UNKNOWN, got %r"
                    % (group, first[group]))
    assert_true(result[0]["pill"]["text"] == "CONFIG UNREADABLE",
                "the failure must be marked: %r" % result[0]["pill"])

    assert_true(second["trade symbols"] == "AAPL, AMZN, META, MSFT, NVDA, TSLA",
                "recovery must restore the real symbols: %r" % second)
    assert_true(second["watch symbols"] == "GOOGL", repr(second))
    assert_true(second["disabled symbols"] == "none", repr(second))
    assert_true(second["config status"] == "OK", repr(second))
    assert_true(result[1]["pill"]["hidden"] is True,
                "the alert pill must clear on recovery: %r" % result[1]["pill"])


# =========================================================================
# the reported defect itself
# =========================================================================
def test_empty_universe_reported_as_ok_is_never_rendered_as_none(tmp_path):
    """The exact payload behind the screenshot must not read as a clean panel."""
    result = _run([{"action": "render", "config": DEGRADED_CONFIG}], tmp_path)
    if result is None:
        return
    rows, pill = result[0]["rows"], result[0]["pill"]

    for group in ("trade symbols", "watch symbols", "disabled symbols"):
        assert_true(rows[group] == "UNKNOWN",
                    "an unverifiable empty universe must render %s as UNKNOWN, "
                    "got %r" % (group, rows[group]))
        assert_true(rows[group] != "none",
                    "%s must never read 'none' for an empty universe" % group)

    assert_true(rows["config status"] != "OK",
                "a degraded config must not report a bare OK: %r"
                % rows["config status"])
    assert_true(pill["hidden"] is False and "DEGRADED" in pill["text"],
                "the degraded state must be visibly marked: %r" % pill)
    assert_true("config warning" in rows,
                "the degraded state must be explained: %r" % rows)


def test_recovery_from_the_degraded_payload_to_the_valid_one(tmp_path):
    result = _run([
        {"action": "poll", "config": DEGRADED_CONFIG},
        {"action": "poll", "config": VALID_CONFIG},
    ], tmp_path)
    if result is None:
        return
    assert_true(result[0]["rows"]["trade symbols"] == "UNKNOWN",
                "degraded must start UNKNOWN: %r" % result[0]["rows"])
    assert_true(
        result[1]["rows"]["trade symbols"] == "AAPL, AMZN, META, MSFT, NVDA, TSLA",
        "a degraded config must not be cached as healthy; recovery must "
        "re-render: %r" % result[1]["rows"])


# =========================================================================
# the backend payload this task verified
# =========================================================================
def test_backend_payload_shape_matches_what_the_frontend_expects(tmp_path):
    """The live backend must still emit the schema the panel binds to."""
    from gui_backend.status_reader import StatusReader

    cfg = StatusReader(ROOT).read_config()
    for field in ("ok", "status", "symbols", "symbols_verified"):
        assert_true(field in cfg,
                    "read_config() must expose %r: %s" % (field, sorted(cfg)))
    assert_true(isinstance(cfg["symbols"], dict),
                "symbols must be a mapping, got %s"
                % type(cfg["symbols"]).__name__)
    assert_true(set(cfg["symbols"]) == {"trade", "watch", "disabled"},
                "unexpected symbol groups: %s" % sorted(cfg["symbols"]))
    for group, value in cfg["symbols"].items():
        assert_true(isinstance(value, list),
                    "symbols[%r] must be a list, got %s"
                    % (group, type(value).__name__))


def _read_config_from_cwd(cwd):
    """read_config() in a fresh interpreter whose CWD is NOT the project root."""
    probe = (
        "import json, os, sys\n"
        "root = %r\n"
        "os.chdir(%r)\n"
        "sys.path.insert(0, root)\n"
        "from gui_backend.status_reader import StatusReader\n"
        "print(json.dumps(StatusReader(root).read_config(), default=str))\n"
        % (str(ROOT), str(cwd))
    )
    completed = subprocess.run([sys.executable, "-c", probe],
                               capture_output=True, text=True, timeout=300,
                               cwd=str(cwd))
    assert_true(completed.returncode == 0,
                "probe failed: %s" % completed.stderr[-1500:])
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_config_loads_from_any_cwd_not_just_the_project_root(tmp_path):
    """REPLACES test_backend_reports_ok_with_an_empty_universe_when_config_is_missing.

    OLD BEHAVIOUR
        bot_config opened strategy_config.json through the bare relative name,
        so resolution depended on os.getcwd(). A process started anywhere else
        - notably the packaged panel launched from Explorer - fell back to
        built-in defaults with an EMPTY symbol universe, and read_config() still
        reported ok=True / status=OK. The old test PINNED that broken result.

    NEW BEHAVIOUR
        the default path is anchored to bot_config.py (with a frozen-build
        fallback that walks up from the executable), so the real config file is
        found regardless of the working directory.

    WHY THE OLD ASSERTION IS INCOMPATIBLE
        it asserted the empty universe that was the defect itself. Keeping it
        would forbid the fix.

    REPLACEMENT INVARIANT (stronger: asserts the correct outcome rather than
    the broken one)
        running from an unrelated CWD returns the SAME configured universe as
        running from the project root.
    """
    cfg = _read_config_from_cwd(tmp_path)

    assert_true(cfg["ok"] is True, "the config must read cleanly: %r" % cfg)
    assert_true(cfg["status"] == "OK", "status: %r" % cfg["status"])
    assert_true(cfg["symbols"]["trade"] == ["AAPL", "AMZN", "META", "MSFT",
                                            "NVDA", "TSLA"],
                "trade symbols must survive a foreign CWD: %r"
                % cfg["symbols"]["trade"])
    assert_true(cfg["symbols"]["watch"] == ["GOOGL"],
                "watch symbols must survive a foreign CWD: %r"
                % cfg["symbols"]["watch"])
    assert_true(cfg["symbols"]["disabled"] == [],
                "disabled symbols: %r" % cfg["symbols"]["disabled"])


def test_config_is_identical_from_project_root_and_foreign_cwd(tmp_path):
    """The CWD must not influence the configuration at all."""
    from gui_backend.status_reader import StatusReader

    here = StatusReader(ROOT).read_config()
    there = _read_config_from_cwd(tmp_path)
    for field in ("ok", "status", "symbols", "trading_mode", "go_live",
                  "b_tier_enabled", "risk_per_trade", "data_source"):
        assert_true(here[field] == there[field],
                    "%s differs by CWD: project-root=%r foreign-cwd=%r"
                    % (field, here[field], there[field]))


def test_default_config_path_is_absolute_and_cwd_independent():
    """The seam must resolve an anchored path, never a bare relative name."""
    import bot_config

    resolved = bot_config._default_config_path()
    assert_true(os.path.isabs(resolved),
                "the default config path must be absolute, got %r" % resolved)
    assert_true(os.path.isfile(resolved),
                "the resolved config must exist: %r" % resolved)
    assert_true(Path(resolved).name == "strategy_config.json",
                "unexpected config filename: %r" % resolved)
    assert_true(Path(resolved).parent == ROOT,
                "the config must resolve to the project root, got %r"
                % resolved)


def test_explicit_relative_path_still_keeps_cwd_semantics(tmp_path):
    """Only the DEFAULT changed; an explicit path is used verbatim."""
    import bot_config

    # An explicit path that does not exist must still degrade to {}.
    missing = bot_config._load_strategy_config(
        str(Path(tmp_path) / "nope.json"))
    assert_true(missing == {},
                "an explicit missing path must fail safe: %r" % missing)

    # An explicit real path must be honoured.
    alt = Path(tmp_path) / "strategy_config.json"
    alt.write_text(json.dumps({"mode": "shadow_live"}), encoding="utf-8")
    loaded = bot_config._load_strategy_config(str(alt))
    assert_true(loaded.get("mode") == "shadow_live",
                "an explicit path must be loaded verbatim: %r" % loaded)


def test_config_seam_never_uses_chdir():
    """The fix must not move the process; that would relocate runtime state.

    Checks for an actual CALL, not the word: the module documents that it does
    not chdir, and that prose must not trip the guard.
    """
    import ast

    source = (ROOT / "bot_config.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = getattr(func, "attr", None) or getattr(func, "id", None)
        assert_true(name != "chdir",
                    "bot_config must never change the working directory "
                    "(line %s)" % getattr(node, "lineno", "?"))
