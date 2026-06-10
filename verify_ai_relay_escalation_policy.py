"""
Verifier for ai_relay/escalation_policy.py.

Proves, with NO network and NO API keys, that the escalation-policy classifier
is a safe, deterministic, fail-closed GREEN tool:

  1. it runs without network and without any API keys in the environment, and
     imports no network / API client libraries
  2. GREEN-only example paths classify GREEN (per finding and overall)
  3. production source example paths classify YELLOW
  4. config / risk / live / order / secrets / runtime-artifact paths classify RED
  5. a mixed GREEN + YELLOW change set returns YELLOW overall
  6. a mixed GREEN + RED change set returns RED overall
  7. an unknown *risky* path fails closed to RED, and an unknown benign path
     fails closed to YELLOW (never silently GREEN)
  8. suspicious diff markers fail closed (conflict / unknown markers -> RED)
  9. every result carries a verdict plus a reason for each finding
 10. running the verifier modifies no production source file

The classifier is pure (no files, no commands, no network), so these tests call
it directly; nothing is mocked because nothing external is touched.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import escalation_policy as ep  # noqa: E402


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


# --------------------------------------------------------------------------- #
# example corpora
# --------------------------------------------------------------------------- #
GREEN_PATHS = [
    "verify_ai_relay_escalation_policy.py",
    "verify_reconciliation.py",
    "tests/test_reconciliation.py",
    "tests/fixtures/sample_trades.csv",
    "data_pipeline_test.py",
    "PROJECT_STATUS.md",
    "ai_relay/README.md",
    "ai_relay/escalation_policy.py",
    "ai_relay/review_packet.py",
    "audit/coverage_report.py",
]

YELLOW_PATHS = [
    "stock_bot_1h.py",
    "strategy/indicators.py",
    "data/provider.py",
    "execution/protection.py",          # broker implementation
    "state/journal_writer.py",          # state implementation
    "execution/reconciliation.py",      # reconciliation implementation
    "export_closed_trades.py",
]

RED_PATHS = [
    "strategy_config.json",             # runtime config
    "bot_config.py",                    # config SSOT
    "live_gates.py",                    # live / readiness gate
    "risk/position_sizer.py",           # risk / sizing
    "execution/order_submit.py",        # order submit path
    ".env",                             # secrets
    "config/api_keys.py",               # API-key handling
    "reports/summary.csv",              # report artifact
    "paper_trade_state_stock.json",     # state artifact
    "execution_journal_stock_1h.csv",   # journal artifact
    "cache_stock.json",                 # cache artifact
    "ai_relay/tasks/verifier_summary.md",  # runtime artifact (even though .md)
]


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_no_api_keys_or_network_required() -> None:
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    try:
        result = ep.classify(GREEN_PATHS + YELLOW_PATHS, ["<<<<<<< HEAD"])
        assert_true(result.level == ep.RED, "marker should drive overall RED")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    for mod in ("openai", "anthropic", "requests"):
        assert_true(mod not in sys.modules, f"{mod} must not be imported by the classifier")

    src = (AI_RELAY / "escalation_policy.py").read_text(encoding="utf-8")
    for banned in ("import openai", "import anthropic", "import requests",
                   "import urllib", "import http.client", "socket.", "subprocess"):
        assert_true(banned not in src, f"classifier must not reference {banned!r}")


def test_green_examples_classify_green() -> None:
    for p in GREEN_PATHS:
        f = ep.classify_path(p)
        assert_true(f.level == ep.GREEN, f"expected GREEN for {p}, got {f.level} ({f.reason})")
    assert_true(ep.classify(GREEN_PATHS).level == ep.GREEN,
                "an all-green change set must be GREEN overall")


def test_production_source_classifies_yellow() -> None:
    for p in YELLOW_PATHS:
        f = ep.classify_path(p)
        assert_true(f.level == ep.YELLOW, f"expected YELLOW for {p}, got {f.level} ({f.reason})")
    assert_true(ep.classify(YELLOW_PATHS).level == ep.YELLOW,
                "a production-source change set must be YELLOW overall")


def test_red_examples_classify_red() -> None:
    for p in RED_PATHS:
        f = ep.classify_path(p)
        assert_true(f.level == ep.RED, f"expected RED for {p}, got {f.level} ({f.reason})")
    assert_true(ep.classify(RED_PATHS).level == ep.RED,
                "a config/risk/live/order/secrets/artifact set must be RED overall")


def test_mixed_green_yellow_returns_yellow() -> None:
    result = ep.classify(["verify_x.py", "strategy/indicators.py", "PROJECT_STATUS.md"])
    assert_true(result.level == ep.YELLOW, f"mixed GREEN+YELLOW must be YELLOW, got {result.level}")


def test_mixed_green_red_returns_red() -> None:
    result = ep.classify(["verify_x.py", "PROJECT_STATUS.md", "strategy_config.json"])
    assert_true(result.level == ep.RED, f"mixed GREEN+RED must be RED, got {result.level}")


def test_unknown_paths_fail_closed() -> None:
    # unknown + risky token -> RED
    for risky in ("mystery/launch_live_account.py", "weird/order_router.py",
                  "unknown/risk_tuner.py"):
        f = ep.classify_path(risky)
        assert_true(f.level == ep.RED, f"unknown risky path must fail closed RED: {risky} -> {f.level}")
    # unknown + benign -> YELLOW (never silently GREEN)
    f = ep.classify_path("tools/widget.py")
    assert_true(f.level == ep.YELLOW, f"unknown benign path must fail closed YELLOW, got {f.level}")


def test_suspicious_markers_fail_closed() -> None:
    for marker in ("<<<<<<< HEAD", ">>>>>>> branch", "git push --force",
                   "submit_order(symbol)", "GO_LIVE = True",
                   "bypass readiness gate", "OPENAI_API_KEY=sk-123",
                   "requests.get(url)", "some weird unflagged token"):
        f = ep.classify_marker(marker)
        assert_true(f.level == ep.RED, f"suspicious marker must be RED: {marker!r} -> {f.level}")
    # the one explicitly-recognised YELLOW marker
    f = ep.classify_marker("large-refactor across 40 files")
    assert_true(f.level == ep.YELLOW, f"large-refactor marker should be YELLOW, got {f.level}")


def test_output_includes_classification_and_reasons() -> None:
    result = ep.classify(["strategy_config.json", "verify_x.py"], ["submit_order()"])
    text = result.render()
    assert_true(text.startswith("VERDICT: RED"), "render must lead with the overall verdict")
    for f in result.findings:
        assert_true(f.level in (ep.GREEN, ep.YELLOW, ep.RED), "each finding must carry a level")
        assert_true(bool(f.reason.strip()), f"each finding must carry a reason: {f}")
        assert_true(f.reason in text and f.subject in text,
                    "render must surface every subject and reason")
    # empty change set is trivially GREEN
    assert_true(ep.classify([]).level == ep.GREEN, "empty change set must be GREEN")


def test_no_production_source_modified() -> None:
    watched = [
        ROOT / "stock_bot_1h.py",
        ROOT / "run_analysis.py",
        ROOT / "live_gates.py",
        ROOT / "bot_config.py",
        AI_RELAY / "escalation_policy.py",
        AI_RELAY / "review_packet.py",
        AI_RELAY / "verifier_summary.py",
    ]
    before = {p: p.stat().st_mtime_ns for p in watched if p.exists()}
    ep.classify(GREEN_PATHS + YELLOW_PATHS + RED_PATHS,
                ["<<<<<<<", "git push", "submit_order()", "large-refactor"])
    for p, mt in before.items():
        assert_true(p.stat().st_mtime_ns == mt, f"production file was modified: {p}")


def main() -> None:
    tests = [
        test_no_api_keys_or_network_required,
        test_green_examples_classify_green,
        test_production_source_classifies_yellow,
        test_red_examples_classify_red,
        test_mixed_green_yellow_returns_yellow,
        test_mixed_green_red_returns_red,
        test_unknown_paths_fail_closed,
        test_suspicious_markers_fail_closed,
        test_output_includes_classification_and_reasons,
        test_no_production_source_modified,
    ]
    passed = 0
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
        passed += 1
    print(f"ALL PASS ({passed}/{len(tests)})")


if __name__ == "__main__":
    main()
