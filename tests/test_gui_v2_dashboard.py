"""GUI v2 Phase 1 dashboard: static frontend regression tests.

Phase 1 is a PRESENTATION-LAYER redesign only. These tests pin the properties
that must survive the redesign, all of them checked against the real
gui/index.html, gui/styles.css and gui/app.js sources.

They deliberately do NOT exercise the backend: no gui_backend module is
imported for behaviour here, and nothing in this file launches a process,
touches a runtime artifact, or contacts a broker.
"""

from __future__ import annotations

import re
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
# Comment-free view of app.js, used wherever a scan must test code rather than
# the prose that describes it.
JS_SOURCE_ONLY = None


def strip_js_comments(source):
    """Drop // and /* */ comments so token scans test CODE, not prose.

    The comments legitimately discuss the things the scans forbid (e.g. the
    Clear handler explains that nothing is truncated), so scanning raw text
    would fail on its own documentation.
    """
    out, i, n = [], 0, len(source)
    while i < n:
        two = source[i:i + 2]
        if two == "//":
            i = source.find("\n", i)
            if i < 0:
                break
        elif two == "/*":
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(source[i])
            i += 1
    return "".join(out)


def css_rule(selector_pattern):
    """Body of the first CSS rule whose selector matches, whitespace-agnostic."""
    match = re.search(selector_pattern + r"\s*\{([^}]*)\}", CSS)
    return match.group(1) if match else None


def js_function(name, source=None):
    """Body of a top-level `function name(...)` in app.js."""
    src = source if source is not None else JS
    start = src.index("function %s(" % name)
    depth, started = 0, False
    for pos in range(src.index("{", start), len(src)):
        if src[pos] == "{":
            depth += 1
            started = True
        elif src[pos] == "}":
            depth -= 1
            if started and depth == 0:
                return src[start:pos + 1]
    raise AssertionError("could not extract %s from app.js" % name)


JS_SOURCE_ONLY = strip_js_comments(JS)


def strip_js_strings(source):
    """Blank out string literals so a scan tests code, not displayed text.

    e.g. the Run button's tooltip contains "GO_LIVE=false" as prose; that is a
    label, not an assignment.
    """
    return re.sub(r'"[^"\n]*"|\'[^\'\n]*\'|`[^`]*`', '""', source)


# Comment-free AND string-free: the strictest view, for assignment scans.
JS_LOGIC_ONLY = strip_js_strings(JS_SOURCE_ONLY)


def js_handler(button_id):
    """Body of the click handler registered for a given element id."""
    marker = '$("%s").addEventListener("click"' % button_id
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
    raise AssertionError("could not extract the %s handler" % button_id)


# =========================================================================
# 1. PAPER MODE is prominently present
# =========================================================================
def test_paper_mode_is_present_and_prominent():
    assert_true("PAPER MODE" in HTML,
                "the dashboard must state PAPER MODE")
    assert_true('id="paperBanner"' in HTML,
                "the paper banner element must exist")
    assert_true('id="paperBannerText"' in HTML,
                "the paper banner text must be addressable")

    banner = re.search(r"\.paper-banner\s*\{[^}]*\}", CSS)
    assert_true(banner is not None, "the paper banner must be styled")
    strong = re.search(r"\.paper-banner strong\s*\{([^}]*)\}", CSS)
    assert_true(strong is not None, "the PAPER MODE text must be styled")

    size = re.search(r"font-size:\s*(\d+(?:\.\d+)?)px", strong.group(1))
    assert_true(size is not None, "PAPER MODE needs an explicit font size")
    paper_px = float(size.group(1))

    # It must be the largest text on the page - louder than the panel title.
    title = re.search(r"\.header__title\s*\{([^}]*)\}", CSS)
    title_px = float(re.search(r"font-size:\s*(\d+(?:\.\d+)?)px",
                               title.group(1)).group(1))
    assert_true(paper_px > title_px,
                "PAPER MODE (%spx) must be larger than the panel title (%spx)"
                % (paper_px, title_px))

    body_px = float(re.search(r"font:\s*(\d+(?:\.\d+)?)px", CSS).group(1))
    assert_true(paper_px >= body_px * 1.3,
                "PAPER MODE (%spx) must dominate body text (%spx)"
                % (paper_px, body_px))


def test_non_paper_mode_escalates_the_banner():
    render = js_function("renderHeader")
    assert_true("paper-banner--alert" in render,
                "a non-paper mode must escalate the banner: %s" % render)
    assert_true('cfg.trading_mode === "paper"' in render,
                "the banner must key off the backend trading_mode")
    alert = re.search(r"\.paper-banner--alert\s*\{([^}]*)\}", CSS)
    assert_true(alert is not None and "--red" in alert.group(1),
                "the alert banner must be red")


# =========================================================================
# 2. GO_LIVE FALSE and B-TIER DISABLED remain visible
# =========================================================================
def test_go_live_and_b_tier_badges_are_present():
    for element in ('id="badgeGoLive"', 'id="badgeBTier"'):
        assert_true(element in HTML, "%s must be present" % element)

    render = js_function("renderHeader")
    assert_true('"GO_LIVE "' in render and '"FALSE"' in render,
                "GO_LIVE FALSE must be rendered: %s" % render)
    assert_true('"B-TIER "' in render and '"DISABLED"' in render,
                "B-TIER DISABLED must be rendered: %s" % render)
    assert_true("cfg.go_live === false" in render,
                "GO_LIVE styling must come from the backend value")
    assert_true("cfg.b_tier_enabled === false" in render,
                "B-tier styling must come from the backend value")


def test_run_state_badge_covers_all_four_states():
    render = js_function("renderHeader")
    for state in ("IDLE", "RUNNING", "BLOCKED", "FAILED"):
        assert_true('"%s"' % state in render,
                    "the header must be able to show %s: %s" % (state, render))


# =========================================================================
# 3. no live-trading button or API invocation exists
# =========================================================================
BANNED_API_CALLS = (
    "submit_alpaca_bracket_order", "submit_stop_loss_order",
    "flatten_position_for_symbol", "submit_order", "cancel_order",
    "close_position", "place_order", "set_go_live", "enable_live",
)


def test_no_live_trading_api_invocation_exists():
    for banned in BANNED_API_CALLS:
        assert_true(banned not in JS,
                    "app.js must never invoke %r" % banned)
        assert_true(banned not in HTML,
                    "index.html must never reference %r" % banned)


def test_no_live_trading_control_exists():
    buttons = re.findall(r"<button[^>]*>(.*?)</button>", HTML, re.S)
    for label in buttons:
        low = re.sub(r"<[^>]+>", "", label).strip().lower()
        for word in ("buy", "sell", "live", "submit order", "place order",
                     "go live", "flatten", "close position"):
            assert_true(word not in low,
                        "suspicious control label %r (contains %r)"
                        % (label.strip(), word))


def test_frontend_never_sets_go_live_or_mode():
    """Assignment is forbidden; comparison is exactly how the panel reads them."""
    for field in ("go_live", "trading_mode", "b_tier_enabled", "GO_LIVE"):
        # `=` not followed by another `=` is an assignment; `===` is a read.
        assignment = re.search(r"\b%s\s*=(?!=)" % field, JS_LOGIC_ONLY)
        assert_true(assignment is None,
                    "the frontend must never assign %r: %r"
                    % (field, assignment.group(0) if assignment else None))


# =========================================================================
# 4. every existing control remains present
# =========================================================================
REQUIRED_CONTROLS = {
    "btnRun": "Run Paper Bot Once",
    "btnStop": "Stop Run",
    "btnRefresh": "Refresh Status",
    "btnAuth": "Test Alpaca Authentication",
    "btnPytest": "Run Pytest",
    "btnVerify": "Run Verifiers",
    "btnLogs": "Open Logs Folder",
    "btnClear": "Clear Visible Output",
}


def test_every_control_is_present_in_the_markup():
    for element_id, label in REQUIRED_CONTROLS.items():
        assert_true('id="%s"' % element_id in HTML,
                    "control %s is missing from the dashboard" % element_id)
        assert_true(label in HTML,
                    "control %s must be labelled %r" % (element_id, label))


def test_every_control_is_wired_to_a_handler():
    for element_id in REQUIRED_CONTROLS:
        assert_true('$("%s").addEventListener' % element_id in JS,
                    "control %s has no click handler" % element_id)


def test_auto_scroll_checkbox_is_present():
    assert_true('id="autoScroll"' in HTML and 'type="checkbox"' in HTML,
                "the auto-scroll checkbox must be present")


def test_console_text_filter_is_present():
    assert_true('id="consoleFilter"' in HTML,
                "the console text filter must be present")
    assert_true('$("consoleFilter").addEventListener("input"' in JS,
                "the filter must be wired to an input handler")


# =========================================================================
# 5. the Run button still obeys the backend gate
# =========================================================================
def test_run_button_obeys_the_backend_launch_gate():
    """The backend decides; the frontend only mirrors status.launch.allowed."""
    header = js_function("renderHeader")
    assert_true("launch.allowed === true" in header,
                "launchAllowed must be assigned from the backend gate: %s"
                % header)

    busy = js_function("setBusy")
    assert_true("!launchAllowed" in busy,
                "the Run button must be disabled unless the backend allows it: %s"
                % busy)
    assert_true('$("btnRun").disabled' in busy,
                "the Run button disabled state must be set in setBusy")


def test_frontend_never_re_derives_the_launch_decision():
    """No client-side reconstruction of the gate is permitted."""
    for banned in ("launchAllowed = true", "launchAllowed=true",
                   "launchAllowed = !", "|| true"):
        assert_true(banned not in JS,
                    "the frontend must not fabricate launch permission: %r"
                    % banned)
    assignments = re.findall(r"launchAllowed\s*=\s*([^;]+);", JS)
    assert_true(assignments, "launchAllowed must be assigned somewhere")
    for expr in assignments:
        expr = expr.strip()
        assert_true(expr in ("false", "launch.allowed === true"),
                    "launchAllowed may only mirror the backend gate, got %r"
                    % expr)


def test_run_handler_calls_start_paper_run_and_respects_refusal():
    handler = js_handler("btnRun")
    assert_true("start_paper_run()" in handler,
                "the Run button must call start_paper_run: %s" % handler)
    assert_true("res.ok" in handler,
                "a backend refusal must be surfaced, not ignored: %s" % handler)
    assert_true("confirmDialog" in handler,
                "the Run button must confirm before launching")


# =========================================================================
# 6. UNKNOWN and verified NONE render differently
# =========================================================================
def test_unknown_and_verified_none_are_distinct():
    tiles = js_function("renderTiles")
    assert_true("open_positions_display" in tiles
                and "open_orders_display" in tiles,
                "broker state must come from the backend display fields: %s"
                % tiles)
    assert_true("positions_verified" in tiles and "orders_verified" in tiles,
                "the verified flags must drive the styling: %s" % tiles)
    assert_true('"unknown"' in tiles and '"ok"' in tiles,
                "verified and unverified states need different styling")

    # The two states must be visually distinguishable in CSS.
    unknown_colour = css_rule(r"\.tile--unknown\s+\.tile__v")
    ok_colour = css_rule(r"\.tile--ok\s+\.tile__v")
    assert_true(unknown_colour is not None and ok_colour is not None,
                "verified and unknown tiles must both be styled")
    assert_true(unknown_colour.strip() != ok_colour.strip(),
                "UNKNOWN and verified NONE must not share a colour (%r vs %r)"
                % (unknown_colour.strip(), ok_colour.strip()))


def test_frontend_never_converts_unknown_into_none_or_zero():
    """The backend decides whether a broker state may read NONE."""
    assert_true('|| "none"' not in js_function("renderTiles"),
                "a tile must never fall back to 'none'")
    tiles = js_function("renderTiles")
    assert_true("UNKNOWN" in tiles,
                "missing values must render UNKNOWN: %s" % tiles)
    # A missing exit code / submitted count must be UNKNOWN, never 0.
    assert_true("=== null || s.exit_code === undefined" in tiles,
                "a missing exit code must be detected explicitly")
    assert_true("s.orders_submitted === null" in tiles,
                "a missing submitted count must be detected explicitly")


def test_status_labels_never_present_non_success_as_success():
    kind = js_function("statusKind")
    assert_true("FAILED_BROKER_STATE_UNKNOWN" in JS
                and "CHILD_BROKER_AUTH_MISMATCH" in JS,
                "every failure status must be recognised")
    assert_true('v === "OK"' in kind,
                "only OK may map to the success styling: %s" % kind)
    label = js_function("statusLabel")
    assert_true("NO_RUN" in label and "INCOMPLETE_SUMMARY" in label,
                "the unverified statuses need explicit labels: %s" % label)


# =========================================================================
# 7. config unreadable does not render empty symbols as none
# =========================================================================
def test_unreadable_config_renders_unknown_not_none():
    symbols_for = js_function("symbolsFor")
    assert_true("cfg.ok !== true" in symbols_for,
                "the ok flag must gate the symbol display: %s" % symbols_for)
    assert_true("UNKNOWN" in symbols_for,
                "an unreadable config must render UNKNOWN: %s" % symbols_for)

    # The UNKNOWN branch must come BEFORE any "none" fallback.
    unknown_at = symbols_for.index("UNKNOWN")
    none_at = symbols_for.index('"none"')
    assert_true(unknown_at < none_at,
                "UNKNOWN must take precedence over the empty-list fallback")


def test_none_requires_a_backend_verified_symbol_universe():
    """"none" is only honest when the backend positively verified the symbols."""
    symbols_for = js_function("symbolsFor")
    assert_true("cfg.symbols_verified !== true" in symbols_for,
                "the verified flag must gate the symbol display: %s"
                % symbols_for)
    assert_true("Array.isArray(list)" in symbols_for,
                "a non-list must never be rendered as a symbol list: %s"
                % symbols_for)
    assert_true("universeIsEmpty(cfg)" in symbols_for,
                "a wholly empty universe must not render as a verified none: %s"
                % symbols_for)


def test_unreadable_config_is_visibly_marked():
    assert_true('id="configStatus"' in HTML,
                "the config card needs a status marker")
    render = js_function("renderConfig")
    assert_true("CONFIG UNREADABLE" in render,
                "an unreadable config must be labelled: %s" % render)
    assert_true("cfg.ok === true" in render,
                "the marker must key off the backend ok flag")


def test_config_values_are_unknown_when_unreadable():
    render = js_function("renderConfig")
    for field in ("risk_per_trade", "data_source"):
        assert_true("healthy ? cfg.%s : UNKNOWN" % field in render,
                    "%s must render UNKNOWN when the config is unreadable: %s"
                    % (field, render))


def test_config_panel_recovers_after_a_transient_failure():
    maybe = js_function("maybeRenderConfig")
    assert_true("configHealthy" in maybe and "configSignature" in maybe,
                "a failed render must be retried on a later poll: %s" % maybe)
    poll = js_function("poll")
    assert_true("maybeRenderConfig" in poll,
                "the poll loop must be able to re-render the config: %s" % poll)


def test_required_config_rows_are_present():
    render = js_function("renderConfig")
    for row in ("trade symbols", "watch symbols", "disabled symbols",
                "risk per trade", "SL ATR", "TP ATR", "data source",
                "B-tier state"):
        assert_true('"%s"' % row in render,
                    "the config panel must show %r: %s" % (row, render))


def test_sl_and_tp_atr_render_unknown_because_the_backend_omits_them():
    """The Configuration card still has no SL/TP source, so it says UNKNOWN.

    gui_backend.status_reader.read_config() exposes no SL/TP ATR multiple, so
    renderConfig must keep saying UNKNOWN rather than sourcing the value
    elsewhere or inventing one.

    Stage 2B-1 note: the SEPARATE current-strategy safety summary does now
    display the ATR geometry, supplied by analytics_reader.read_strategy_summary
    from strategy_config.json. That is a real backend field, not an invention,
    so the "must not invent a source" check is scoped to renderConfig - which is
    what it was always about - rather than to the whole file.
    """
    from gui_backend.status_reader import StatusReader   # import for the check
    payload_fields = StatusReader.read_config.__doc__ or ""
    render = js_function("renderConfig")
    assert_true('["SL ATR", UNKNOWN]' in render,
                "SL ATR must render UNKNOWN: %s" % render)
    assert_true('["TP ATR", UNKNOWN]' in render,
                "TP ATR must render UNKNOWN: %s" % render)
    assert_true("sl_atr" not in render and "tp_atr" not in render,
                "renderConfig must not invent an SL/TP source")
    # Wherever the frontend DOES show ATR geometry it must read it from the
    # backend payload, never from a literal baked into the UI.
    safety = js_function("renderStrategySafety")
    assert_true("s.sl_atr_mult" in safety and "s.tp_atr_mult" in safety,
                "the safety summary must read ATR geometry from the payload")
    for literal in ('"1.5"', '"2.0"', "1.5 ATR", "2.0 ATR"):
        assert_true(literal not in safety,
                    "the safety summary must not hardcode %r" % literal)


# =========================================================================
# 8. polling creates exactly one recurring timer
# =========================================================================
def test_polling_creates_exactly_one_recurring_timer():
    intervals = re.findall(r"setInterval\s*\(", JS)
    assert_true(len(intervals) == 1,
                "exactly one setInterval is permitted, found %d" % len(intervals))
    assert_true(re.search(r"setInterval\(poll,\s*POLL_INTERVAL_MS\)", JS),
                "the single timer must drive poll()")
    assert_true(re.search(r"POLL_INTERVAL_MS\s*=\s*750", JS),
                "the polling interval must remain 750 ms")


def test_no_other_recurring_timer_is_created():
    assert_true("setTimeout" not in JS,
                "no additional timers may be introduced")
    assert_true("requestAnimationFrame" not in JS,
                "no animation loop may be introduced")


def test_the_timer_is_cleared_before_being_replaced():
    boot = js_function("boot")
    assert_true("clearInterval(pollTimer)" in boot,
                "a re-boot must not stack timers: %s" % boot)


# =========================================================================
# 9. clear output does not call a backend delete/truncate method
# =========================================================================
def test_clear_output_is_dom_only():
    handler = js_handler("btnClear")
    assert_true("clear_output" not in handler,
                "Clear must not call the backend clear_output(): %s" % handler)
    for banned in ("delete", "truncate", "remove_log", "unlink", "api()"):
        assert_true(banned not in handler,
                    "Clear must not invoke %r: %s" % (banned, handler))
    assert_true('$("console").innerHTML = ""' in handler,
                "Clear must empty the DOM console: %s" % handler)
    assert_true("consoleLines = []" in handler,
                "Clear must also drop the retained lines: %s" % handler)


def test_no_backend_buffer_or_log_mutation_from_the_frontend():
    """Scans CODE only - the comments legitimately discuss these words."""
    for banned in ("clear_output", "delete_log", "truncate", "unlink",
                   "remove_run_log"):
        assert_true(banned not in JS_SOURCE_ONLY,
                    "the frontend must never mutate backend state via %r"
                    % banned)


def test_console_filter_is_presentation_only():
    render = js_function("renderConsole")
    assert_true("api(" not in render,
                "filtering must never contact the backend: %s" % render)
    assert_true("matchesFilter" in render,
                "filtering must reuse the retained lines: %s" % render)


def test_streaming_is_preserved():
    poll = js_function("poll")
    assert_true("read_output(cursor)" in poll,
                "real-time streaming must be preserved: %s" % poll)
    assert_true("cursor = out.cursor" in poll,
                "the streaming cursor must keep advancing: %s" % poll)
    append = js_function("appendLines")
    assert_true("autoScroll" in append,
                "auto-scroll must still apply while streaming")


# =========================================================================
# 10. no external URL or resource dependency
# =========================================================================
def test_no_external_resource_dependency():
    for source, name in ((HTML, "index.html"), (CSS, "styles.css"),
                         (JS, "app.js")):
        for banned in ("http://", "https://", "//cdn", "cdnjs", "unpkg",
                       "googleapis", "jsdelivr", "@import url(",
                       "fonts.google"):
            assert_true(banned not in source,
                        "%s must not reference %r" % (name, banned))


def test_no_network_api_is_used():
    for banned in ("fetch(", "XMLHttpRequest", "WebSocket", "navigator.send",
                   "EventSource", "importScripts"):
        assert_true(banned not in JS,
                    "app.js must not use %r" % banned)


def test_only_local_relative_assets_are_referenced():
    for match in re.findall(r'(?:href|src)="([^"]+)"', HTML):
        assert_true(not match.startswith(("http", "//")),
                    "external asset reference: %r" % match)
        assert_true(match in ("styles.css", "app.js"),
                    "unexpected asset reference: %r" % match)


def test_document_declares_utf8():
    assert_true('<meta charset="utf-8">' in HTML,
                "the document must declare UTF-8")


# =========================================================================
# 11. launch diagnostics remain present
# =========================================================================
DIAGNOSTIC_FIELDS = (
    "frozen", "executable_path", "project_root", "python_interpreter",
    "bot_script", "config_file", "cwd", "alpaca_key_present",
    "alpaca_secret_present", "problems",
)


def test_launch_diagnostics_remain_present():
    assert_true('id="paths"' in HTML, "the launch-paths panel must exist")
    render = js_function("renderPaths")
    for field in DIAGNOSTIC_FIELDS:
        assert_true("info.%s" % field in render,
                    "diagnostic field %r must still be rendered: %s"
                    % (field, render))


def test_diagnostics_live_in_a_collapsed_section():
    assert_true("<details" in HTML and 'id="advanced"' in HTML,
                "advanced diagnostics must be collapsible")
    details = re.search(r"<details[^>]*id=\"advanced\"[^>]*>", HTML)
    assert_true(details is not None, "the advanced section must be a <details>")
    assert_true("open" not in details.group(0),
                "the advanced section must start COLLAPSED: %s"
                % details.group(0))
    advanced = HTML[HTML.index('id="advanced"'):]
    assert_true('id="paths"' in advanced,
                "launch paths must sit inside the collapsed section")


def test_safety_state_panel_is_retained():
    assert_true('id="safety"' in HTML, "the safety-state panel must remain")
    render = js_function("renderSafety")
    for field in ("entries_blocked", "latch_engaged", "latch_reason",
                  "generation_status"):
        assert_true("safety.%s" % field in render,
                    "safety field %r must still be rendered" % field)


def test_verifier_results_panel_is_retained():
    assert_true('id="verifierBox"' in HTML, "the verifier panel must remain")
    assert_true("renderVerifiers" in JS, "verifier rendering must remain")


# =========================================================================
# 12. existing pywebview API method names are preserved
# =========================================================================
EXPECTED_API_CALLS = (
    "get_status", "get_last_run", "read_output", "start_paper_run", "stop_run",
    "test_authentication", "run_pytest", "run_verifiers", "open_logs_folder",
)


def test_existing_api_method_names_are_preserved():
    for name in EXPECTED_API_CALLS:
        assert_true(re.search(r"\.%s\(" % name, JS),
                    "the frontend must still call %s()" % name)


def test_frontend_calls_only_methods_the_backend_exposes():
    from gui_backend.controller import DesktopApi
    exposed = {n for n in dir(DesktopApi) if not n.startswith("_")}
    called = set(re.findall(r"(?:await\s+)?a(?:pi\(\))?\.(\w+)\(", JS))
    unknown = called - exposed
    assert_true(not unknown,
                "the frontend calls methods the backend does not expose: %s"
                % sorted(unknown))


def test_no_new_backend_method_is_required():
    """Phase 1 must not depend on a backend field or method that does not exist."""
    from gui_backend.controller import DesktopApi
    for phase2 in ("get_progress", "get_symbol_analytics", "get_metrics",
                   "can_run", "get_equity_curve"):
        assert_true(phase2 not in JS,
                    "Phase 1 must not call a Phase 2 method: %r" % phase2)
        assert_true(not hasattr(DesktopApi, phase2),
                    "unexpected backend method %r" % phase2)


# =========================================================================
# layout / safety extras
# =========================================================================
def test_no_horizontal_page_scrolling():
    assert_true("overflow-x: hidden" in CSS,
                "the page must never scroll horizontally")
    body = re.search(r"html,\s*body\s*\{([^}]*)\}", CSS)
    assert_true(body is not None and "overflow-x: hidden" in body.group(1),
                "the document body must suppress horizontal scrolling")


def test_layout_is_viewport_bounded_for_1280x720():
    assert_true("100vh" in CSS, "the layout must be bounded by the viewport")
    grid = re.search(r"\.grid\s*\{([^}]*)\}", CSS)
    assert_true(grid is not None and "min-height: 0" in grid.group(1),
                "the grid must allow inner scrolling instead of page growth")
    assert_true("minmax(0," in CSS,
                "grid columns must be allowed to shrink below content width")


def test_no_credential_value_enters_the_dom():
    for banned in ("ALPACA_API_KEY", "ALPACA_API_SECRET", "api_key",
                   "secret_key", "apiKey", "apiSecret"):
        assert_true(banned not in JS,
                    "app.js must never reference %r" % banned)
        assert_true(banned not in HTML,
                    "index.html must never reference %r" % banned)
    render = js_function("renderPaths")
    assert_true("alpaca_key_present" in render,
                "only the presence boolean may be shown")


def test_no_excessive_animation():
    assert_true("@keyframes" not in CSS, "no keyframe animation is permitted")
    assert_true("animation:" not in CSS, "no animation shorthand is permitted")
