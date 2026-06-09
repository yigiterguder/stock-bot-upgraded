"""
Review-packet generator for the AI relay subsystem.

Builds a single, self-contained Markdown packet describing the current working
state of the repo, so it can later be handed to an OpenAI structured-review
step. This task ONLY assembles the packet from local, read-only git data plus
optional pre-computed summaries; it does NOT call OpenAI or Anthropic, and it
never mutates the repository.

Sources gathered (all read-only):
  * git status --short
  * git diff --stat
  * git diff --check          (whitespace / conflict-marker lint)
  * git log --oneline -3
  * optional latest verifier summary       (if a summary file is present)
  * optional run_analysis.py summary        (if a summary file is present)

Output:
  * ai_relay/tasks/review_packet.md   (the ONLY file this script writes)

Hard safety rules (mirrors ai_relay/api_bridge.py discipline):
  * No network. No API keys are read or required.
  * The only shell commands allowed are read-only git queries
    (``git status`` / ``git diff`` / ``git log``). Anything else fails closed.
  * It never runs ``git add`` / ``commit`` / ``push`` / ``reset`` / ``checkout``
    and never touches trading / strategy / risk / live config or runtime state.
  * The output path is fixed under ai_relay/tasks/ (a gitignored runtime dir).

Run:  python ai_relay/review_packet.py        (writes the packet, prints path)
"""

from __future__ import annotations

import argparse
import datetime
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"
PACKET = TASKS / "review_packet.md"              # the only write target

# Optional pre-computed summaries. These live under the gitignored tasks/ dir;
# if a producer dropped one there we fold it into the packet, otherwise we note
# it is unavailable. We never *execute* the verifiers or run_analysis here.
DEFAULT_VERIFIER_SUMMARY = TASKS / "verifier_summary.txt"
DEFAULT_RUN_ANALYSIS_SUMMARY = TASKS / "run_analysis_summary.txt"


# --------------------------------------------------------------------------- #
# fail-closed subprocess discipline: read-only git queries only
# --------------------------------------------------------------------------- #
_READ_ONLY_GIT = {"status", "diff", "log"}


def fail_closed(reason: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"REVIEW-PACKET FAIL-CLOSED: {reason}")
    raise SystemExit(2)


def _is_allowed(cmd: list[str]) -> bool:
    """Only read-only git queries are permitted."""
    return len(cmd) >= 2 and cmd[0] == "git" and cmd[1] in _READ_ONLY_GIT


def _raw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Thin indirection around subprocess.run so tests can record/replace it."""
    return subprocess.run(cmd, **kwargs)


def _run_git(args: list[str]) -> subprocess.CompletedProcess:
    """Run a read-only git query (allowlisted), capturing text output."""
    cmd = ["git", *args]
    if not _is_allowed(cmd):
        fail_closed(f"Refusing to run disallowed command: {cmd}")
    return _raw_run(
        cmd,
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=True,
    )


# --------------------------------------------------------------------------- #
# section collectors
# --------------------------------------------------------------------------- #
def _git_text(args: list[str], *, hard: bool = True) -> str:
    """Run a git query and return stdout. If hard, a nonzero rc is fail-closed."""
    cp = _run_git(args)
    if hard and cp.returncode != 0:
        fail_closed(f"`git {' '.join(args)}` failed (rc={cp.returncode}): {cp.stderr}")
    return (cp.stdout or "").rstrip("\n")


def collect_status() -> str:
    out = _git_text(["status", "--short"])
    return out if out else "(working tree clean)"


def collect_diff_stat() -> str:
    out = _git_text(["diff", "--stat"])
    return out if out else "(no unstaged changes)"


def collect_diff_check() -> str:
    """`git diff --check` returns nonzero when it finds issues; that is data,
    not a failure of this script, so we do not fail closed on it."""
    cp = _run_git(["diff", "--check"])
    out = (cp.stdout or "").rstrip("\n")
    if cp.returncode == 0 and not out:
        return "clean (no whitespace or conflict-marker issues)"
    return out or f"(diff --check rc={cp.returncode})"


def collect_recent_commits() -> str:
    out = _git_text(["log", "--oneline", "-3"])
    return out if out else "(no commits)"


def collect_optional_summary(path: Path, label: str) -> str:
    try:
        if path.exists() and path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
    except OSError as exc:  # pragma: no cover - defensive
        return f"({label} unreadable: {type(exc).__name__})"
    return f"({label} not available)"


# --------------------------------------------------------------------------- #
# packet assembly
# --------------------------------------------------------------------------- #
def _fenced(body: str) -> str:
    return f"```\n{body}\n```"


def build_packet(
    *,
    verifier_summary_path: Optional[Path] = None,
    run_analysis_summary_path: Optional[Path] = None,
    generated_at: Optional[str] = None,
) -> str:
    """Assemble the review packet Markdown and return it as a string.

    Pure with respect to the filesystem except for the read-only git queries
    and optional summary reads; it does NOT write anything.
    """
    vpath = verifier_summary_path or DEFAULT_VERIFIER_SUMMARY
    rpath = run_analysis_summary_path or DEFAULT_RUN_ANALYSIS_SUMMARY
    stamp = generated_at or datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat(timespec="seconds")

    sections = [
        "# AI Relay Review Packet",
        "",
        f"_Generated: {stamp}_  ",
        "_Source: local read-only git state. No network, no API calls._",
        "",
        "## git status --short",
        _fenced(collect_status()),
        "",
        "## git diff --stat",
        _fenced(collect_diff_stat()),
        "",
        "## git diff --check",
        _fenced(collect_diff_check()),
        "",
        "## recent commits (git log --oneline -3)",
        _fenced(collect_recent_commits()),
        "",
        "## latest verifier summary (optional)",
        _fenced(collect_optional_summary(vpath, "verifier summary")),
        "",
        "## run_analysis.py summary (optional)",
        _fenced(collect_optional_summary(rpath, "run_analysis summary")),
        "",
    ]
    return "\n".join(sections)


def generate(
    *,
    verifier_summary_path: Optional[Path] = None,
    run_analysis_summary_path: Optional[Path] = None,
    generated_at: Optional[str] = None,
) -> Path:
    """Build the packet and write it to the fixed tasks/ path. Returns the path."""
    text = build_packet(
        verifier_summary_path=verifier_summary_path,
        run_analysis_summary_path=run_analysis_summary_path,
        generated_at=generated_at,
    )
    TASKS.mkdir(parents=True, exist_ok=True)
    PACKET.write_text(text, encoding="utf-8")
    return PACKET


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate the AI relay review packet (read-only git, no network)."
    )
    parser.add_argument(
        "--verifier-summary",
        type=Path,
        default=None,
        help="optional path to a pre-computed verifier summary file",
    )
    parser.add_argument(
        "--run-analysis-summary",
        type=Path,
        default=None,
        help="optional path to a pre-computed run_analysis.py summary file",
    )
    args = parser.parse_args(argv)

    path = generate(
        verifier_summary_path=args.verifier_summary,
        run_analysis_summary_path=args.run_analysis_summary,
    )
    print(f"Review packet written: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
