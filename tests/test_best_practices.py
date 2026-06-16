"""
Test for the error-handling section of the AI relay best-practices doc.

This is documentation coverage only: it reads ``docs/best_practices.md`` and
asserts that the fail-closed error-handling guidance (§8) is present and intact.
It runs no trading / config / risk / order / broker / live / readiness code, makes
no network call, and writes nothing — it only reads the doc.

The intent is to keep the operator guidance from silently regressing: the relay's
whole safety story rests on "any error resolves to no-GREEN, no-commit", so the
section that states that for human operators must not drift or disappear.

Run:  python tests/test_best_practices.py     (standalone; mirrors verify_*.py)
      pytest tests/test_best_practices.py      (also collected as test_* funcs)
"""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent      # repo root
DOC = ROOT / "docs" / "best_practices.md"


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _doc_text() -> str:
    assert_true(DOC.exists() and DOC.is_file(), f"best-practices doc not found: {DOC}")
    text = DOC.read_text(encoding="utf-8")
    assert_true(text.strip() != "", "best-practices doc is empty")
    return text


def test_error_handling_section_present() -> None:
    text = _doc_text()
    assert_true(
        "## 8. Treat every error as fail-closed" in text,
        "the error-handling section heading (§8) is missing",
    )
    assert_true(
        "Errors are not exceptions to the safety model" in text,
        "the section's fail-closed framing sentence is missing",
    )


def test_error_handling_covers_core_fail_closed_practices() -> None:
    text = _doc_text()
    required = [
        # a failed external (OpenAI) call must never become a GREEN
        "A failed external call is never a GREEN.",
        # a failed verifier / run_analysis check is treated as the worse verdict
        "A failed check is a RED.",
        # never suppress an error by relaxing a gate
        "Investigate, don't suppress.",
        # a half-finished run leaves only regenerable task/log state
        "A partial or interrupted run leaves only discardable state.",
    ]
    for needle in required:
        assert_true(needle in text, f"error-handling practice missing: {needle!r}")


def test_quick_checklist_includes_error_handling() -> None:
    text = _doc_text()
    assert_true(
        "Errors treated as fail-closed" in text,
        "the quick checklist is missing the fail-closed errors item",
    )


def main() -> None:
    tests = [
        test_error_handling_section_present,
        test_error_handling_covers_core_fail_closed_practices,
        test_quick_checklist_includes_error_handling,
    ]
    passed = 0
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
        passed += 1
    print(f"ALL PASS ({passed}/{len(tests)})")


if __name__ == "__main__":
    main()
