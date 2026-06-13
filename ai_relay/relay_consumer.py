"""
Relay consumer for the AI relay subsystem.

Lets Claude Code safely *consume* an external review without ever calling a
model. It reads the OpenAI review that ``openai_review.py`` produced
(``ai_relay/tasks/chatgpt_review.md``), runs the local deterministic
``escalation_policy`` over what the review references, reconciles that against
the reviewer's own stated verdict, and writes a local action summary to
``ai_relay/tasks/relay_action_summary.md``.

Hard safety rules (mirror review_packet.py / escalation_policy.py discipline):
  * No network. No API keys are read or required.
  * Anthropic and OpenAI are never imported or called.
  * No shell commands are run at all.
  * The ONLY input read is ai_relay/tasks/chatgpt_review.md (fail-closed if it
    is missing or empty).
  * The ONLY file written is ai_relay/tasks/relay_action_summary.md (a gitignored
    runtime artifact).
  * It changes no trading / strategy / risk / live / order / broker /
    account-mode / readiness config or runtime; it only *labels* and summarises.

Classification is fail-closed: an unparseable reviewer verdict is treated as
YELLOW (never silently GREEN), and any risky path or suspicious marker the
review mentions can only raise the effective severity, never lower it.

Run:  python ai_relay/relay_consumer.py        (reads the review, writes summary)
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"

REVIEW = TASKS / "chatgpt_review.md"             # the ONLY input read
SUMMARY = TASKS / "relay_action_summary.md"      # the ONLY file written

# Local, deterministic classifier (no network, no API keys). Imported from the
# sibling ai_relay package directory.
sys.path.insert(0, str(BASE))
import escalation_policy as ep  # noqa: E402


GREEN, YELLOW, RED = ep.GREEN, ep.YELLOW, ep.RED


# Substrings that promote a review line to a "suspicious marker" handed to the
# escalation policy. Kept conservative on purpose: it is safer to over-escalate
# a benign mention than to miss a risky instruction.
_MARKER_TRIGGERS = (
    "<<<<<<<", ">>>>>>>", "=======",
    "git push", "--force", "force-with-lease", "force push",
    "submit_order", "cancel_order", "replace_order",
    "go_live", "force_live", "account_mode", '"live"', "= live",
    "bypass", "override", "skip_gate", "disable_gate", "ignore_gate",
    "api_key", "apikey", "secret", "password", "private key", "sk-",
    "http://", "https://", "requests.", "urllib", "socket(", "aiohttp",
    "large-refactor", "mass-rename", "bulk-move", "large refactor",
)

# Path-like tokens: anything carrying a slash, or a basename with a known
# source/data/doc extension. Used to feed escalation_policy.classify_path.
_PATH_EXT = (
    "py", "json", "csv", "md", "txt", "cfg", "ini", "yaml", "yml",
    "toml", "lock", "env", "pem", "key", "rst",
)
_PATH_RE = re.compile(
    r"(?:[\w.\-/\\]+/[\w.\-/\\]+)"                      # contains a slash
    r"|(?:[\w.\-]+\.(?:" + "|".join(_PATH_EXT) + r"))"  # basename.ext
)

_VERDICT_RE = re.compile(r"\bclassification\b[^A-Za-z]*\b(GREEN|YELLOW|RED)\b", re.IGNORECASE)
_COMMIT_SAFE_RE = re.compile(r"local commit safe[^A-Za-z]*\b(yes|no)\b", re.IGNORECASE)


def fail_closed(reason: str) -> NoReturn:
    print(f"RELAY-CONSUMER FAIL-CLOSED: {reason}")
    raise SystemExit(2)


# --------------------------------------------------------------------------- #
# input: read ONLY the local review (fail-closed when absent/empty)
# --------------------------------------------------------------------------- #
def read_review() -> str:
    if not REVIEW.exists() or not REVIEW.is_file():
        fail_closed(
            f"Review not found: {REVIEW}. Run openai_review.py first."
        )
    text = REVIEW.read_text(encoding="utf-8")
    if not text.strip():
        fail_closed(f"Review is empty: {REVIEW}")
    return text


# --------------------------------------------------------------------------- #
# extraction (pure string parsing; no side effects)
# --------------------------------------------------------------------------- #
def extract_stated_verdict(text: str) -> Optional[str]:
    m = _VERDICT_RE.search(text)
    return m.group(1).upper() if m else None


def extract_commit_safe(text: str) -> Optional[bool]:
    m = _COMMIT_SAFE_RE.search(text)
    if not m:
        return None
    return m.group(1).lower() == "yes"


def extract_paths(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for raw in _PATH_RE.findall(text):
        tok = raw.strip().strip(".,;:()[]{}\"'`")
        if tok and tok not in seen:
            seen.add(tok)
            found.append(tok)
    return found


def extract_markers(text: str) -> list[str]:
    markers: list[str] = []
    for line in text.splitlines():
        low = line.lower()
        if any(trig in low for trig in _MARKER_TRIGGERS):
            markers.append(line.strip())
    return markers


# --------------------------------------------------------------------------- #
# analysis
# --------------------------------------------------------------------------- #
@dataclass
class Analysis:
    stated_verdict: Optional[str]
    commit_safe: Optional[bool]
    paths: list[str]
    markers: list[str]
    classification: ep.Classification
    effective: str
    recommended_action: str
    notes: list[str] = field(default_factory=list)


def _recommend(effective: str, commit_safe: Optional[bool]) -> str:
    if effective == RED:
        return "ESCALATE — do NOT commit; human approval required."
    if effective == YELLOW:
        return "HOLD — human review recommended before any local commit."
    # effective GREEN
    if commit_safe is False:
        return "HOLD — reviewer marked local commit NOT safe; do not commit."
    if commit_safe is None:
        return "HOLD — reviewer did not confirm commit safety; confirm before commit."
    return "PROCEED — reviewer and local policy agree the local commit is safe."


def analyze(text: str) -> Analysis:
    stated = extract_stated_verdict(text)
    commit_safe = extract_commit_safe(text)
    paths = extract_paths(text)
    markers = extract_markers(text)

    classification = ep.classify(paths, markers)

    notes: list[str] = []
    # Fail-closed: an unparseable reviewer verdict is treated as YELLOW.
    effective_stated = stated or YELLOW
    if stated is None:
        notes.append("Reviewer verdict could not be parsed; treated as YELLOW (fail-closed).")

    effective = ep.worst([effective_stated, classification.level])

    # Surface a reviewer/policy disagreement explicitly.
    if stated == GREEN and classification.level in (YELLOW, RED):
        notes.append(
            f"MISMATCH: reviewer said GREEN but local policy found {classification.level}."
        )
    if commit_safe is False and effective == GREEN:
        notes.append("Reviewer marked local commit NOT safe despite a GREEN verdict.")

    return Analysis(
        stated_verdict=stated,
        commit_safe=commit_safe,
        paths=paths,
        markers=markers,
        classification=classification,
        effective=effective,
        recommended_action=_recommend(effective, commit_safe),
        notes=notes,
    )


# --------------------------------------------------------------------------- #
# summary rendering / output
# --------------------------------------------------------------------------- #
def _fmt_bool(value: Optional[bool]) -> str:
    if value is None:
        return "unstated"
    return "yes" if value else "no"


def render_summary(analysis: Analysis, *, generated_at: Optional[str] = None) -> str:
    stamp = generated_at or datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat(timespec="seconds")

    lines = [
        "# AI Relay — Local Action Summary",
        "",
        f"_Generated: {stamp}_  ",
        "_Source: ai_relay/tasks/chatgpt_review.md (local, read-only). "
        "No network, no API calls._",
        "",
        f"**Effective verdict: {analysis.effective}**",
        f"**Recommended action: {analysis.recommended_action}**",
        "",
        "## Reviewer (as stated in the review)",
        f"- Stated classification: {analysis.stated_verdict or '(unparseable)'}",
        f"- Local commit safe: {_fmt_bool(analysis.commit_safe)}",
        "",
        "## Local escalation-policy findings",
        f"- Policy verdict: {analysis.classification.level}",
    ]

    if analysis.classification.findings:
        for f in analysis.classification.findings:
            lines.append(f"  - [{f.level}] {f.subject} — {f.reason}")
    else:
        lines.append("  - (no paths or suspicious markers referenced by the review)")

    lines.append("")
    lines.append("## Notes")
    if analysis.notes:
        for note in analysis.notes:
            lines.append(f"- {note}")
    else:
        lines.append("- none")
    lines.append("")

    return "\n".join(lines)


def produce(*, generated_at: Optional[str] = None) -> Path:
    """Read the review, analyse it, and write the local action summary."""
    text = read_review()
    analysis = analyze(text)
    summary = render_summary(analysis, generated_at=generated_at)
    TASKS.mkdir(parents=True, exist_ok=True)
    SUMMARY.write_text(summary, encoding="utf-8")
    return SUMMARY


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Consume the OpenAI review locally and write an action summary "
        "(no network, no API keys)."
    )
    parser.parse_args(argv)

    path = produce()
    print(f"Relay action summary written: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
