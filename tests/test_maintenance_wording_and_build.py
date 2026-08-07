"""Maintenance regressions: report wording accuracy + a spec-safe build script.

FIX 1 - the readiness report's B-tier execution line used to read
"(signals are logged, not traded)". That was true only while
b_tier_trade_enabled was false; once B-tier began executing in paper the line
asserted the opposite of reality. The replacement must state PAPER execution
without implying LIVE approval, and must change no metric, gate or verdict.

FIX 2 - build_gui_exe.bat used to pass the packaging options on the command
line, which makes PyInstaller regenerate and overwrite the TRACKED
StockBotControlPanel.spec on every build. It must build from the spec instead.

Nothing here runs PyInstaller, the bot, the exporter, run_analysis.py or
Alpaca, and nothing writes outside tmp_path.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analysis import readiness_report                  # noqa: E402

try:
    import pytest
except ImportError:                                    # pragma: no cover
    pytest = None


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


STALE_WORDING = "signals are logged, not traded"

BAT = ROOT / "build_gui_exe.bat"
SPEC = ROOT / "StockBotControlPanel.spec"


def _cfg(b_tier_enabled):
    """Minimal config in the shape render_readiness_markdown consumes."""
    return {
        "execution": {"b_tier_trade_enabled": b_tier_enabled,
                      "b_tier_size_mult": 0.25},
        "per_rank_gates": {"A": {"enabled": True}, "B": {"enabled": False}},
        "per_symbol_gates": {},
        "symbols": {"trade_symbols": ["NVDA"]},
        "live_gates": {},
    }


def _payload():
    return {
        "scope": "canonical",
        "authoritative_scope": "current_strategy_epoch",
        "trades": 14, "r_eligible_trades": 14,
        "expectancy_r": -0.9317, "profit_factor": 0.1475,
        "win_rate": 0.0714, "max_drawdown_pct": 24.63,
        "max_consecutive_losses": 13,
        "per_symbol": {}, "per_rank": {"B": {
            "trades": 6, "expectancy_r": -0.943, "profit_factor": 0.0,
            "win_rate": 0.0}},
        "generated_at_utc": "2026-08-07T10:44:36+00:00",
        "current_strategy_epoch": {
            "scope": "current_strategy_epoch",
            "strategy_epoch_id": "A_PLUS_B_PAPER_V1",
            "strategy_epoch_since_utc": "2026-08-06T22:18:52+00:00",
            "target_r_eligible_trades": 100,
            "trades": 0, "r_eligible_trades": 0,
            "remaining_r_eligible_trades": 100,
            "a_trades": 0, "a_r_eligible_trades": 0,
            "b_trades": 0, "b_r_eligible_trades": 0,
            "unknown_rank_trades": 0,
            "expectancy_r": None, "profit_factor": None, "win_rate": None,
            "max_drawdown_pct": None, "max_consecutive_losses": 0,
            "meets_trade_target": False, "data_quality_failures": [],
        },
    }


def _render(b_tier_enabled, gate_ok=False, gate_reasons=("trades=0 < required 100",)):
    return readiness_report.render_readiness_markdown(
        _payload(), _cfg(b_tier_enabled), gate_ok, list(gate_reasons))


# =========================================================================
# FIX 1 - report wording
# =========================================================================
def test_enabled_b_tier_does_not_claim_signals_are_not_traded():
    md = _render(True)
    assert_true(STALE_WORDING not in md,
                "the stale wording must not appear when B-tier executes")


def test_enabled_b_tier_is_identified_as_paper_execution():
    md = _render(True)
    line = [ln for ln in md.splitlines() if "execution enabled:" in ln]
    assert_true(len(line) == 1, "expected exactly one execution-enabled line: %r" % line)
    assert_true("**yes**" in line[0], repr(line[0]))
    assert_true("paper execution" in line[0].lower(),
                "B-tier execution must be identified as PAPER: %r" % line[0])


def test_enabled_b_tier_never_implies_live_approval():
    md = _render(True)
    line = [ln for ln in md.splitlines() if "execution enabled:" in ln][0]
    assert_true("not approved for live" in line.lower(),
                "the line must disclaim live approval: %r" % line)
    for banned in ("live ready", "live-ready", "live approved", "approved for live trading",
                   "go live", "go_live"):
        assert_true(banned not in line.lower().replace("not approved for live", ""),
                    "the line must not imply live eligibility (%r): %r" % (banned, line))


def test_disabled_b_tier_reads_no_without_the_stale_qualifier():
    md = _render(False)
    line = [ln for ln in md.splitlines() if "execution enabled:" in ln]
    assert_true(len(line) == 1, repr(line))
    assert_true("**no**" in line[0], repr(line[0]))
    assert_true(STALE_WORDING not in md,
                "the stale wording must not appear in either state")


def test_stale_wording_is_gone_from_the_generator_source():
    source = (ROOT / "analysis" / "readiness_report.py").read_text(encoding="utf-8")
    rendered = [ln for ln in source.splitlines()
                if STALE_WORDING in ln and not ln.strip().startswith("#")]
    assert_true(rendered == [],
                "the stale wording must not survive in emitted output: %s" % rendered)


def test_verdict_and_gates_are_unchanged_by_the_wording_fix():
    """The wording touches no metric, gate or verdict."""
    blocked = _render(True, gate_ok=False, gate_reasons=["trades=0 < required 100"])
    assert_true("**Overall verdict: LIVE BLOCKED**" in blocked, blocked[:400])
    assert_true("- trades=0 < required 100" in blocked,
                "failed gates must still be listed verbatim")

    ready = _render(True, gate_ok=True, gate_reasons=[])
    assert_true("**Overall verdict: LIVE READY**" in ready, ready[:400])
    assert_true("- none" in ready, "an all-clear must still render")

    # The B-tier execution flag must not leak into the verdict either way.
    on = _render(True, gate_ok=False, gate_reasons=["x"])
    off = _render(False, gate_ok=False, gate_reasons=["x"])
    for md in (on, off):
        assert_true("**Overall verdict: LIVE BLOCKED**" in md,
                    "the B-tier flag must not change the verdict")


def test_epoch_section_and_metrics_are_untouched():
    md = _render(True)
    for expected in ("## Current strategy epoch",
                     "`A_PLUS_B_PAPER_V1`",
                     "**0 / 100**",
                     "max_consecutive_losses: **0**"):
        assert_true(expected in md, "missing %r from the report" % expected)
    # Undefined epoch statistics still render n/a, never 0.
    epoch_block = md.split("## Current strategy epoch", 1)[1].split("##", 1)[0]
    assert_true("expectancy_r: **n/a**" in epoch_block, epoch_block)
    assert_true("profit_factor(R): **n/a**" in epoch_block, epoch_block)


def test_observed_b_tier_metrics_still_render():
    md = _render(True)
    assert_true("- observed: trades=6" in md,
                "the observed B-tier sample must still be reported")


# =========================================================================
# FIX 2 - build script builds from the tracked spec
# =========================================================================
def test_build_script_and_spec_both_exist():
    assert_true(BAT.is_file(), "build_gui_exe.bat must exist")
    assert_true(SPEC.is_file(), "StockBotControlPanel.spec must be tracked and present")


def test_build_script_references_the_spec():
    text = BAT.read_text(encoding="utf-8")
    assert_true("StockBotControlPanel.spec" in text,
                "the build script must build from the tracked spec")
    assert_true(re.search(r"-m\s+PyInstaller", text),
                "the build must still go through the venv's PyInstaller")


def test_build_script_has_no_spec_regenerating_options():
    """These options make PyInstaller write a NEW spec over the tracked one."""
    text = BAT.read_text(encoding="utf-8")
    command = "\n".join(ln for ln in text.splitlines()
                        if not ln.strip().upper().startswith("REM"))
    for option in ("--onefile", "--onedir", "--windowed", "--noconsole",
                   "--console", "--name", "--add-data", "--add-binary",
                   "--hidden-import", "--hiddenimport", "--icon",
                   "--paths", "--collect-all", "--specpath"):
        assert_true(option not in command,
                    "%r regenerates the spec; put it in the spec instead" % option)
    assert_true("desktop_app.py" not in command,
                "passing the entry script regenerates the spec; the spec names it")


def test_build_script_never_deletes_or_overwrites_the_spec():
    text = BAT.read_text(encoding="utf-8")
    command = "\n".join(ln for ln in text.splitlines()
                        if not ln.strip().upper().startswith("REM"))
    for pattern in (r"del\s+[^\n]*\.spec", r"erase\s+[^\n]*\.spec",
                    r"move\s+[^\n]*\.spec", r"copy\s+[^\n]*\.spec",
                    r">\s*[^\n]*\.spec"):
        assert_true(re.search(pattern, command, re.IGNORECASE) is None,
                    "the build script must not modify the spec (%s)" % pattern)


def test_build_script_keeps_its_safety_scaffolding():
    text = BAT.read_text(encoding="utf-8")
    assert_true('cd /d "%~dp0"' in text,
                "the working-directory setup must be preserved")
    assert_true(".venv\\Scripts\\python.exe" in text,
                "the venv interpreter check must be preserved")
    assert_true("--noconfirm" in text and "--clean" in text,
                "the clean, non-interactive build flags must be preserved")


def test_spec_still_encodes_everything_the_old_command_line_passed():
    """Building from the spec must not silently drop packaging options."""
    spec = SPEC.read_text(encoding="utf-8")
    assert_true("datas=[('gui', 'gui')]" in spec.replace('"', "'"),
                "the spec must bundle the gui assets")
    for hidden in ("webview.platforms.edgechromium", "clr_loader"):
        assert_true(hidden in spec, "the spec must keep hidden import %r" % hidden)
    assert_true("console=False" in spec,
                "the spec must keep the windowed (console=False) build")
    assert_true("name='StockBotControlPanel'" in spec.replace('"', "'"),
                "the spec must keep the executable name")
    assert_true("desktop_app.py" in spec, "the spec must name the entry script")


def test_spec_bundles_no_runtime_or_report_data():
    """reports/ and runtime state must never become bundled authoritative data."""
    spec = SPEC.read_text(encoding="utf-8")
    for banned in ("reports", "closed_trades", "strategy_config",
                   "execution_journal", "paper_trade_state",
                   "execution_telemetry", "live_readiness"):
        assert_true(banned not in spec,
                    "the spec must not bundle %r as runtime data" % banned)
