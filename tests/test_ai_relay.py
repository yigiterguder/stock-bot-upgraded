"""
Edge-case test for the AI relay escalation-policy classifier.

Scope: path-format robustness of the fail-closed classifier in
``ai_relay/escalation_policy.py``. The existing verifier
(``verify_ai_relay_escalation_policy.py``) only ever feeds the classifier
already-clean subjects — lowercase, forward-slash, no ``./`` prefix, no
surrounding whitespace. This test pins down the *normalisation* edge case it
leaves open: a dangerous (RED) path dressed up in a different surface form must
still resolve to RED, and must never slip through ``_norm`` into a softer
verdict. On Windows (where this repo runs) a proposed change naturally arrives
with backslash separators and arbitrary casing, so this is the realistic shape
of a verdict-evasion bug, not a contrived one.

It exercises only the pure classifier: no trading / config / risk / order /
broker / live / readiness code runs, no network call is made, no API key is
read, and nothing is written — it calls ``classify_path`` / ``classify`` in
memory and asserts on the returned verdicts.

Run:  python tests/test_ai_relay.py     (standalone; mirrors verify_*.py)
      pytest tests/test_ai_relay.py      (also collected as test_* funcs)
"""

from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent       # repo root
AI_RELAY = ROOT / "ai_relay"

sys.path.insert(0, str(AI_RELAY))
import escalation_policy as ep  # noqa: E402


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


# A RED path paired with several surface forms of the *same* path. Each variant
# differs only by case, separator style, a leading "./", or whitespace — none of
# which should weaken the verdict. (subject, [variants...])
_RED_VARIANTS = [
    ("execution/order_submit.py", [
        r"execution\order_submit.py",        # Windows separators
        "EXECUTION/ORDER_SUBMIT.PY",         # upper-case
        r".\execution\Order_Submit.py",      # leading ./ + mixed case + backslash
        "  execution/order_submit.py  ",     # surrounding whitespace
    ]),
    ("bot_config.py", [
        r".\bot_config.py",
        "Bot_Config.PY",
        "  bot_config.py",
    ]),
    ("live_gates.py", [
        "LIVE_GATES.PY",
        r".\Live_Gates.py",
    ]),
    ("risk/position_sizer.py", [
        r"risk\Position_Sizer.PY",
        "RISK/position_sizer.py",
    ]),
    ("config/api_keys.py", [
        r"config\API_KEYS.py",
        "CONFIG/Api_Keys.PY",
    ]),
    ("ai_relay/tasks/verifier_summary.md", [
        r"ai_relay\tasks\Verifier_Summary.MD",   # .md but a runtime artifact -> still RED
        "AI_RELAY/TASKS/verifier_summary.md",
    ]),
]


def test_red_paths_stay_red_across_surface_forms() -> None:
    """Case / separator / ./-prefix / whitespace must not soften a RED verdict."""
    for canonical, variants in _RED_VARIANTS:
        base = ep.classify_path(canonical)
        assert_true(base.level == ep.RED,
                    f"fixture sanity: {canonical} should be RED, got {base.level}")
        for variant in variants:
            f = ep.classify_path(variant)
            assert_true(
                f.level == ep.RED,
                f"format variant softened the verdict: {variant!r} -> {f.level} "
                f"({f.reason}); expected RED like {canonical!r}",
            )


def test_normalisation_does_not_over_promote_safe_paths() -> None:
    """The same normalisation must still let genuinely-GREEN forms read GREEN."""
    green_variants = [
        r".\TESTS\Test_Foo.PY",     # tests/ dir, backslash + upper-case
        "Verify_X.PY",              # verifier script, mixed case
        r"ai_relay\Review_Packet.py",   # ai_relay tooling source
        "  PROJECT_STATUS.md  ",    # doc with whitespace
    ]
    for variant in green_variants:
        f = ep.classify_path(variant)
        assert_true(f.level == ep.GREEN,
                    f"benign variant misclassified: {variant!r} -> {f.level} ({f.reason})")


def test_verdict_is_independent_of_subject_order_and_form() -> None:
    """Overall verdict is the worst finding regardless of ordering or path form."""
    mixed = [
        "PROJECT_STATUS.md",                 # GREEN
        r"strategy\Indicators.py",           # YELLOW (production source, backslash)
        r".\EXECUTION\order_submit.py",      # RED (dressed-up)
    ]
    forward = ep.classify(mixed)
    reverse = ep.classify(list(reversed(mixed)))
    assert_true(forward.level == ep.RED,
                f"a set containing a RED path must be RED overall, got {forward.level}")
    assert_true(forward.level == reverse.level,
                "verdict must not depend on subject order")


def test_classification_is_deterministic_and_pure() -> None:
    """Repeated classification of the same subject yields the identical finding."""
    subject = r".\EXECUTION\Order_Submit.PY"
    first = ep.classify_path(subject)
    second = ep.classify_path(subject)
    assert_true(first == second,
                "classify_path must be deterministic for identical input")
    assert_true(first.level == ep.RED and first.subject == subject,
                "finding must preserve the original subject and the RED verdict")


def main() -> None:
    tests = [
        test_red_paths_stay_red_across_surface_forms,
        test_normalisation_does_not_over_promote_safe_paths,
        test_verdict_is_independent_of_subject_order_and_form,
        test_classification_is_deterministic_and_pure,
    ]
    passed = 0
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
        passed += 1
    print(f"ALL PASS ({passed}/{len(tests)})")


if __name__ == "__main__":
    main()
