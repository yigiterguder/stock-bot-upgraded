"""
Verifier-summary producer for the AI relay subsystem.

Runs the repo's local verification commands and distils the result into a single
concise Markdown summary that downstream relay steps (e.g. review_packet.py) can
fold in. This task ONLY executes local, fail-closed commands; it does NOT call
OpenAI or Anthropic, reads no API keys, and never contacts the network.

Commands executed (the ONLY ones permitted; anything else fails closed):
  * python verify_*.py        (each root verifier script)
  * python run_analysis.py    (offline readiness pipeline)
  * git status --short         (short working-tree summary)

Output:
  * ai_relay/tasks/verifier_summary.md   (the ONLY file this script writes)

The summary records, for an at-a-glance GREEN/RED read:
  * a UTC timestamp
  * verifier pass/fail counts
  * the names (and return codes) of any failed verifiers
  * the run_analysis.py exit result
  * a short git status
  * a single clear PASS / FAIL verdict

Hard safety rules (mirror ai_relay/review_packet.py discipline):
  * No network. No API keys are read or required.
  * Only the allowlisted local commands above may run; anything else fails
    closed before it is executed.
  * It never runs git add / commit / push / reset / checkout and never touches
    trading / strategy / risk / order / broker / live / readiness config or
    runtime state. (It only *reads* their pass/fail outcome via the verifiers.)
  * The output path is fixed under ai_relay/tasks/ (a gitignored runtime dir).
  * Failures are summarised fail-closed: any failing verifier or a non-zero
    run_analysis exit forces a FAIL verdict and is named, never hidden.

Run:  python ai_relay/verifier_summary.py     (writes the summary, prints path)
"""

from __future__ import annotations

import argparse
import datetime
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"
SUMMARY = TASKS / "verifier_summary.md"          # the only write target

RUN_ANALYSIS = "run_analysis.py"


# --------------------------------------------------------------------------- #
# fail-closed subprocess discipline: a tiny allowlist of local commands
# --------------------------------------------------------------------------- #
def fail_closed(reason: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"VERIFIER-SUMMARY FAIL-CLOSED: {reason}")
    raise SystemExit(2)


def _is_python(exe: str) -> bool:
    """True if `exe` is a python interpreter invocation we launched."""
    return exe == sys.executable or os.path.basename(exe).lower().startswith("python")


def _is_local_script(name: str) -> bool:
    """True only for a bare root-level script filename we are allowed to run."""
    if "/" in name or "\\" in name or ".." in name:
        return False
    if name == RUN_ANALYSIS:
        return True
    return name.startswith("verify_") and name.endswith(".py")


def _is_allowed(cmd: list[str]) -> bool:
    """Permit only `git status --short`, `python verify_*.py`, `python run_analysis.py`."""
    if cmd == ["git", "status", "--short"]:
        return True
    if len(cmd) == 2 and _is_python(cmd[0]) and _is_local_script(cmd[1]):
        return True
    return False


def _raw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Thin indirection around subprocess.run so tests can record/replace it."""
    return subprocess.run(cmd, **kwargs)


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run an allowlisted local command from the repo root, capturing output."""
    if not _is_allowed(cmd):
        fail_closed(f"Refusing to run disallowed command: {cmd}")
    return _raw_run(
        cmd,
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=True,
    )


# --------------------------------------------------------------------------- #
# collectors
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class VerifierResult:
    name: str
    returncode: int

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def discover_verifiers() -> list[Path]:
    """All root-level verify_*.py scripts, sorted for stable output."""
    return sorted(REPO_ROOT.glob("verify_*.py"))


def run_verifier(path: Path) -> VerifierResult:
    cp = _run([sys.executable, path.name])
    return VerifierResult(name=path.name, returncode=cp.returncode)


def run_run_analysis() -> int:
    cp = _run([sys.executable, RUN_ANALYSIS])
    return cp.returncode


def collect_git_status_short() -> str:
    cp = _run(["git", "status", "--short"])
    out = (cp.stdout or "").rstrip("\n")
    return out if out else "(working tree clean)"


# --------------------------------------------------------------------------- #
# summary assembly
# --------------------------------------------------------------------------- #
def _fenced(body: str) -> str:
    return f"```\n{body}\n```"


def build_summary(
    *,
    results: list[VerifierResult],
    run_analysis_rc: int,
    git_status: str,
    generated_at: Optional[str] = None,
) -> str:
    """Assemble the Markdown summary string. Pure; writes nothing."""
    stamp = generated_at or datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat(timespec="seconds")

    failed = [r for r in results if not r.ok]
    passed = len(results) - len(failed)
    analysis_ok = run_analysis_rc == 0
    verdict_pass = not failed and analysis_ok

    if failed:
        failed_block = "\n".join(f"- {r.name} (rc={r.returncode})" for r in failed)
    else:
        failed_block = "(none)"

    analysis_note = "OK" if analysis_ok else "FAILED"

    sections = [
        "# AI Relay Verifier Summary",
        "",
        f"_Generated: {stamp}_  ",
        "_Source: local verifier scripts + run_analysis.py. No network, no API calls._",
        "",
        f"## Verdict: {'PASS' if verdict_pass else 'FAIL'}",
        "",
        "## Verifiers",
        f"- Passed: {passed}/{len(results)}",
        f"- Failed: {len(failed)}",
        "",
        "### Failed verifiers",
        _fenced(failed_block),
        "",
        "## run_analysis.py",
        f"- exit code: {run_analysis_rc} ({analysis_note})",
        "",
        "## git status --short",
        _fenced(git_status),
        "",
    ]
    return "\n".join(sections)


def generate(
    *,
    verifiers: Optional[list[Path]] = None,
    generated_at: Optional[str] = None,
) -> Path:
    """Run all checks and write the summary to the fixed tasks/ path. Returns it."""
    verifiers = discover_verifiers() if verifiers is None else verifiers
    results = [run_verifier(p) for p in verifiers]
    run_analysis_rc = run_run_analysis()
    git_status = collect_git_status_short()

    text = build_summary(
        results=results,
        run_analysis_rc=run_analysis_rc,
        git_status=git_status,
        generated_at=generated_at,
    )
    TASKS.mkdir(parents=True, exist_ok=True)
    SUMMARY.write_text(text, encoding="utf-8")
    return SUMMARY


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Produce the AI relay verifier summary (local commands, no network)."
    )
    parser.parse_args(argv)
    path = generate()
    print(f"Verifier summary written: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
