"""
Claude-next-prompt generator for the AI relay subsystem.

After the relay pipeline finishes, this produces a single, safe, *local* prompt
that Claude Code can read to decide what to do next. It turns the consumer's
``relay_action_summary.md`` (and, optionally, the raw ``chatgpt_review.md``) into
an explicit Claude Code instruction whose strictness matches the relay verdict.

It is purely local string work:
  * It calls neither OpenAI nor Anthropic, reads no API keys, and uses no network.
  * It executes no shell commands.
  * The ONLY input read is ai_relay/tasks/relay_action_summary.md (primary) plus
    an optional read of ai_relay/tasks/chatgpt_review.md for extra context.
  * The ONLY file written is ai_relay/tasks/claude_next_prompt.md (a gitignored
    runtime artifact).
  * It changes no trading / strategy / risk / order / broker / live /
    account-mode / readiness config or runtime.

Verdict -> prompt mapping:
  * PROCEED / GREEN  -> continue the next smallest GREEN task only, with the
                        standing no-runtime / no-push constraints attached.
  * HOLD / YELLOW    -> stop and ask the user, including the reason and any
                        files/markers involved.
  * ESCALATE / RED   -> hard stop; "do not continue automatically".
  * missing / empty / unparseable summary -> fail closed: write an ESCALATE-style
                        hard-stop prompt (never a GREEN prompt) and exit non-zero.

Severity is taken as the worst of the parsed verdict and recommended action, so a
risky verdict can never be downgraded by a stray "PROCEED".

Run:  python ai_relay/claude_next_prompt.py   (writes the prompt, prints path)
"""

from __future__ import annotations

import argparse
import datetime
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
TASKS = BASE / "tasks"

ACTION_SUMMARY = TASKS / "relay_action_summary.md"   # primary input
REVIEW = TASKS / "chatgpt_review.md"                 # optional input
PROMPT = TASKS / "claude_next_prompt.md"             # the ONLY file written


GREEN, YELLOW, RED = "GREEN", "YELLOW", "RED"
_LEVEL = {GREEN: 0, YELLOW: 1, RED: 2}
_ACTION_LEVEL = {"PROCEED": 0, "HOLD": 1, "ESCALATE": 2}
_LEVEL_NAME = {0: GREEN, 1: YELLOW, 2: RED}

_VERDICT_RE = re.compile(r"effective verdict:\s*(GREEN|YELLOW|RED)", re.IGNORECASE)
_ACTION_RE = re.compile(r"recommended action:\s*(PROCEED|HOLD|ESCALATE)", re.IGNORECASE)
_ACTION_LINE_RE = re.compile(r"recommended action:\s*(.+)", re.IGNORECASE)
_FINDING_RE = re.compile(r"^\s*-\s*\[(GREEN|YELLOW|RED)\]\s*(.+?)\s*$", re.MULTILINE)

# Standing constraints that ride along on every generated prompt.
_STANDING = (
    "- Do NOT modify trading runtime, config, risk, order, broker, live, "
    "account, or readiness behavior.\n"
    "- Do NOT push; a GREEN verdict authorises a local commit only."
)


# --------------------------------------------------------------------------- #
# parsing (pure; no side effects)
# --------------------------------------------------------------------------- #
def _read_optional(path: Path) -> Optional[str]:
    try:
        if path.exists() and path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:  # pragma: no cover - defensive
        return None
    return None


def _search(rx: re.Pattern[str], text: str) -> Optional[str]:
    m = rx.search(text)
    return m.group(1).upper() if m else None


def _extract_findings(text: str) -> list[str]:
    """Non-GREEN escalation-policy findings, as 'LEVEL subject — reason' lines."""
    out: list[str] = []
    for level, body in _FINDING_RE.findall(text):
        if level.upper() != GREEN:
            out.append(f"[{level.upper()}] {body}")
    return out


def _extract_notes(text: str) -> list[str]:
    """Bulleted lines under a '## Notes' heading (excluding a bare 'none')."""
    notes: list[str] = []
    in_notes = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("## notes"):
            in_notes = True
            continue
        if in_notes:
            if stripped.startswith("## "):
                break
            if stripped.startswith("- "):
                body = stripped[2:].strip()
                if body and body.lower() != "none":
                    notes.append(body)
    return notes


@dataclass
class Decision:
    category: str                       # GREEN / YELLOW / RED
    degraded: bool                      # missing / empty / unparseable summary
    verdict: Optional[str] = None
    action: Optional[str] = None
    action_text: str = ""
    findings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def decide(summary_text: Optional[str]) -> Decision:
    if not summary_text or not summary_text.strip():
        return Decision(category=RED, degraded=True)

    verdict = _search(_VERDICT_RE, summary_text)
    action = _search(_ACTION_RE, summary_text)
    findings = _extract_findings(summary_text)
    notes = _extract_notes(summary_text)
    m = _ACTION_LINE_RE.search(summary_text)
    action_text = m.group(1).strip().strip("*").strip() if m else ""

    levels = []
    if verdict is not None:
        levels.append(_LEVEL[verdict])
    if action is not None:
        levels.append(_ACTION_LEVEL[action])

    if not levels:
        # content present but neither verdict nor action parseable -> fail closed
        return Decision(category=RED, degraded=True, findings=findings, notes=notes)

    level = max(levels)  # worst-of: a risky signal can never be downgraded
    return Decision(
        category=_LEVEL_NAME[level],
        degraded=False,
        verdict=verdict,
        action=action,
        action_text=action_text,
        findings=findings,
        notes=notes,
    )


# --------------------------------------------------------------------------- #
# prompt rendering
# --------------------------------------------------------------------------- #
def _review_excerpt(review_text: Optional[str], max_lines: int = 12) -> list[str]:
    if not review_text or not review_text.strip():
        return []
    lines = [ln.rstrip() for ln in review_text.splitlines() if ln.strip()]
    return lines[:max_lines]


def _details_block(decision: Decision, review_text: Optional[str]) -> list[str]:
    out: list[str] = []
    if decision.action_text:
        out.append(f"- Relay reason: {decision.action_text}")
    for f in decision.findings:
        out.append(f"- Finding: {f}")
    for n in decision.notes:
        out.append(f"- Note: {n}")
    excerpt = _review_excerpt(review_text)
    if excerpt:
        out.append("- Reviewer notes (from chatgpt_review.md):")
        out.extend(f"    {ln}" for ln in excerpt)
    if not out:
        out.append("- (no additional detail available in the relay summary)")
    return out


def render_prompt(decision: Decision, review_text: Optional[str] = None,
                  *, generated_at: Optional[str] = None) -> str:
    stamp = generated_at or datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat(timespec="seconds")

    header = [
        "# Claude Code — Next Action (auto-generated; local only)",
        "",
        f"_Generated: {stamp}_  ",
        "_Source: ai_relay/tasks/relay_action_summary.md. "
        "No network, no API calls, no Anthropic, no OpenAI._",
        "",
    ]

    if decision.degraded:
        body = [
            "Relay verdict: UNKNOWN (relay_action_summary.md is missing, empty, or "
            "unparseable) — treated as ESCALATE (fail-closed).",
            "",
            "## Instruction",
            "HARD STOP. Do not continue automatically. The relay action summary "
            "could not be read, so no GREEN continuation is permitted.",
            "Ask the user, or re-run the relay pipeline, before doing anything else.",
            "Do NOT commit. Do NOT push.",
            "",
            "## Standing constraints",
            _STANDING,
            "",
            "## Details",
            *_details_block(decision, review_text),
            "",
        ]
        return "\n".join(header + body)

    if decision.category == GREEN:
        body = [
            "Relay verdict: GREEN — recommended action: PROCEED.",
            "",
            "## Instruction",
            "Continue with the next smallest GREEN task in the AI relay subsystem "
            "only. Keep the change minimal and self-contained (ai_relay tooling, "
            "its verifiers, docs, and PROJECT_STATUS).",
            "After implementing, run the verifier suite and run_analysis, then make "
            "a local commit only.",
            "",
            "## Standing constraints",
            _STANDING,
            "",
        ]
        return "\n".join(header + body)

    if decision.category == YELLOW:
        body = [
            "Relay verdict: YELLOW — recommended action: HOLD.",
            "",
            "## Instruction",
            "STOP and ask the user before doing anything else. Do not continue "
            "automatically and do not commit.",
            "",
            "## Why (reason / files / markers involved)",
            *_details_block(decision, review_text),
            "",
            "## Standing constraints",
            _STANDING,
            "",
        ]
        return "\n".join(header + body)

    # RED
    body = [
        "Relay verdict: RED — recommended action: ESCALATE.",
        "",
        "## Instruction",
        "HARD STOP. Do not continue automatically. Human approval is required "
        "before any further action.",
        "Do NOT commit. Do NOT push.",
        "",
        "## Why (reason / files / markers involved)",
        *_details_block(decision, review_text),
        "",
        "## Standing constraints",
        _STANDING,
        "",
    ]
    return "\n".join(header + body)


# --------------------------------------------------------------------------- #
# generation
# --------------------------------------------------------------------------- #
def generate(*, generated_at: Optional[str] = None) -> tuple[Path, int]:
    """Read the summary, render the next-prompt, and write it. Returns (path, rc).

    rc is 0 on a cleanly parsed verdict, 2 (fail-closed) when the summary is
    missing / empty / unparseable. The prompt file is always written.
    """
    summary_text = _read_optional(ACTION_SUMMARY)
    review_text = _read_optional(REVIEW)
    decision = decide(summary_text)
    prompt = render_prompt(decision, review_text, generated_at=generated_at)
    TASKS.mkdir(parents=True, exist_ok=True)
    PROMPT.write_text(prompt, encoding="utf-8")
    return PROMPT, (2 if decision.degraded else 0)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate Claude Code's next-action prompt from the relay "
        "action summary (local, no network, no API keys)."
    )
    parser.parse_args(argv)

    path, rc = generate()
    if rc == 0:
        print(f"Claude next prompt written: {path}")
    else:
        print(f"CLAUDE-NEXT-PROMPT FAIL-CLOSED: summary unreadable; "
              f"wrote hard-stop prompt: {path}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
