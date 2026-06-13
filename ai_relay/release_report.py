"""
Release/report helper for the AI relay subsystem.

A read-only report generator that summarises the current state of the AI relay
subsystem before a push or a handoff, so an operator can see at a glance whether
things look push-ready. It only *reads* local repo/relay state and writes a
single Markdown report.

Hard safety rules (mirror ai_relay/review_packet.py discipline):
  * No network. No API keys are read or required.
  * OpenAI and Anthropic are never imported or called.
  * The only shell commands permitted are read-only git queries
    (``git status`` / ``git log`` / ``git ls-files``). Anything else fails closed.
  * It never runs git add / commit / push / reset / checkout, never deletes or
    modifies STOP.lock, and never touches trading / strategy / risk / order /
    broker / live / account-mode / readiness config or runtime.
  * The ONLY file written is ai_relay/tasks/release_report.md (a gitignored
    runtime artifact).
  * Missing optional inputs are reported explicitly ("not present"), never
    silently hidden.

The "push-ready" field is informational only: it never triggers a push. Pushing
remains a separate, explicitly human-approved step.

Run:  python ai_relay/release_report.py     (writes the report, prints path)
"""

from __future__ import annotations

import argparse
import datetime
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"

REPORT = TASKS / "release_report.md"             # the ONLY file written
VERIFIER_SUMMARY = TASKS / "verifier_summary.md"
PIPELINE_STATUS = TASKS / "relay_pipeline_status.md"
STOP_LOCK = BASE / "STOP.lock"

RECENT_COMMITS = 5

_VS_VERDICT_RE = re.compile(r"##\s*Verdict:\s*(PASS|FAIL)", re.IGNORECASE)
_VS_PASSED_RE = re.compile(r"Passed:\s*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_PL_OVERALL_RE = re.compile(r"\*\*Overall:\s*(OK|FAILED)\*\*", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# fail-closed subprocess discipline: read-only git queries only
# --------------------------------------------------------------------------- #
_READ_ONLY_GIT = {"status", "log", "ls-files"}


def fail_closed(reason: str) -> NoReturn:
    print(f"RELEASE-REPORT FAIL-CLOSED: {reason}")
    raise SystemExit(2)


def _is_allowed(cmd: list[str]) -> bool:
    return len(cmd) >= 2 and cmd[0] == "git" and cmd[1] in _READ_ONLY_GIT


def _raw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Thin indirection around subprocess.run so tests can record/replace it."""
    return subprocess.run(cmd, **kwargs)


def _run_git(args: list[str]) -> subprocess.CompletedProcess:
    cmd = ["git", *args]
    if not _is_allowed(cmd):
        fail_closed(f"Refusing to run disallowed command: {cmd}")
    return _raw_run(cmd, cwd=str(REPO_ROOT), text=True, capture_output=True)


def _git_text(args: list[str], *, hard: bool = True) -> str:
    cp = _run_git(args)
    if hard and cp.returncode != 0:
        fail_closed(f"`git {' '.join(args)}` failed (rc={cp.returncode}): {cp.stderr}")
    return (cp.stdout or "").rstrip("\n")


# --------------------------------------------------------------------------- #
# collectors (all read-only)
# --------------------------------------------------------------------------- #
def collect_status() -> str:
    out = _git_text(["status", "--short"])
    return out if out else "(working tree clean)"


def collect_recent_commits() -> str:
    out = _git_text(["log", "--oneline", f"-{RECENT_COMMITS}"])
    return out if out else "(no commits)"


def collect_relay_components() -> list[str]:
    """Tracked ai_relay/*.py modules (excludes the gitignored tasks/ outputs)."""
    out = _git_text(["ls-files", "ai_relay"], hard=False)
    comps = []
    for line in out.splitlines():
        rel = line.strip().replace("\\", "/")
        if rel.endswith(".py") and "/tasks/" not in rel:
            comps.append(rel)
    return sorted(comps)


def _read_optional(path: Path) -> Optional[str]:
    try:
        if path.exists() and path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:  # pragma: no cover - defensive
        return None
    return None


def verifier_summary_facts() -> tuple[bool, Optional[str], Optional[str]]:
    """Return (present, verdict, counts) for the verifier summary, if any."""
    text = _read_optional(VERIFIER_SUMMARY)
    if text is None:
        return False, None, None
    vm = _VS_VERDICT_RE.search(text)
    pm = _VS_PASSED_RE.search(text)
    verdict = vm.group(1).upper() if vm else None
    counts = f"{pm.group(1)}/{pm.group(2)}" if pm else None
    return True, verdict, counts


def pipeline_status_facts() -> tuple[bool, Optional[str], Optional[str]]:
    """Return (present, overall, full_text) for the pipeline status, if any."""
    text = _read_optional(PIPELINE_STATUS)
    if text is None:
        return False, None, None
    om = _PL_OVERALL_RE.search(text)
    overall = om.group(1).upper() if om else None
    return True, overall, text


# --------------------------------------------------------------------------- #
# push-readiness
# --------------------------------------------------------------------------- #
def assess_push_ready(
    *, stop_lock: bool, vs_present: bool, vs_verdict: Optional[str],
    pl_present: bool, pl_overall: Optional[str],
) -> tuple[str, list[str]]:
    """Return ('yes'|'no'|'unknown', reasons)."""
    blockers: list[str] = []
    if stop_lock:
        blockers.append("STOP.lock is present (relay halted)")
    if vs_present and vs_verdict == "FAIL":
        blockers.append("verifier summary verdict is FAIL")
    if pl_present and pl_overall == "FAILED":
        blockers.append("latest pipeline status is FAILED")

    if blockers:
        return "no", blockers
    if vs_present and vs_verdict == "PASS":
        note = ["verifiers PASS and no blocking conditions"]
        if not pl_present:
            note.append("(pipeline status not present)")
        return "yes", note
    # No blockers, but no positive verifier evidence -> cannot confirm.
    return "unknown", ["no verifier_summary.md evidence to confirm a green state"]


# --------------------------------------------------------------------------- #
# report assembly
# --------------------------------------------------------------------------- #
def _fenced(body: str) -> str:
    return f"```\n{body}\n```"


def build_report(*, generated_at: Optional[str] = None) -> str:
    stamp = generated_at or datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat(timespec="seconds")

    stop_lock = STOP_LOCK.exists()
    vs_present, vs_verdict, vs_counts = verifier_summary_facts()
    pl_present, pl_overall, pl_text = pipeline_status_facts()
    push_ready, reasons = assess_push_ready(
        stop_lock=stop_lock, vs_present=vs_present, vs_verdict=vs_verdict,
        pl_present=pl_present, pl_overall=pl_overall,
    )

    components = collect_relay_components()
    comp_block = "\n".join(f"- {c}" for c in components) if components else "(none tracked)"

    sections = [
        "# AI Relay — Release Report",
        "",
        f"_Generated: {stamp}_  ",
        "_Source: local read-only git + relay task files. "
        "No network, no API calls, no Anthropic, no OpenAI._",
        "",
        f"**Push-ready: {push_ready.upper()}**",
        *[f"- {r}" for r in reasons],
        "_(informational only — pushing always requires explicit human approval)_",
        "",
        "## STOP.lock",
        ("PRESENT — relay is halted; human review required."
         if stop_lock else "absent"),
        "",
        "## Verifier summary",
        (f"- verdict: {vs_verdict or '(unparseable)'}\n- passed: {vs_counts or '(unparseable)'}"
         if vs_present else "(verifier_summary.md not present — run verifier_summary.py)"),
        "",
        "## Latest pipeline status",
        (_fenced(pl_text.rstrip("\n")) if pl_present
         else "(relay_pipeline_status.md not present — run relay_pipeline.py)"),
        "",
        "## git status --short",
        _fenced(collect_status()),
        "",
        f"## recent commits (git log --oneline -{RECENT_COMMITS})",
        _fenced(collect_recent_commits()),
        "",
        "## tracked relay components",
        comp_block,
        "",
    ]
    return "\n".join(sections)


def generate(*, generated_at: Optional[str] = None) -> Path:
    text = build_report(generated_at=generated_at)
    TASKS.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(text, encoding="utf-8")
    return REPORT


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate the AI relay release report (read-only git + relay "
        "task files; no network, no API keys)."
    )
    parser.parse_args(argv)
    path = generate()
    print(f"Release report written: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
