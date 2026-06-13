"""
Local relay pipeline runner for the AI relay subsystem.

A single command that drives the Claude-Code-first <-> OpenAI-review pipeline by
orchestrating the already-built ai_relay components in the correct order. It
adds no review/classification logic of its own; it only sequences existing
pieces and fails closed the moment one of them does.

Order of steps (each delegates to an existing module):
  1. verifier summary    -> ai_relay/verifier_summary.py    (local checks, no net)
  2. review packet        -> ai_relay/review_packet.py        (read-only git, no net)
  3. OpenAI review         -> ai_relay/openai_review.py        (the ONLY OpenAI path)
  4. relay consumer        -> ai_relay/relay_consumer.py       (local classify, no net)
  5. Claude next prompt    -> ai_relay/claude_next_prompt.py   (local prompt, no net)
  6. final pipeline status -> ai_relay/tasks/relay_pipeline_status.md (this file)

Hard safety rules (mirror the rest of the subsystem):
  * --dry-run needs no API key and makes no network call; OpenAI is reached ONLY
    through openai_review.py, and only in real mode.
  * Anthropic is never imported, called, or required; no Anthropic key is read.
  * This runner executes NO shell commands itself (it does not even import
    subprocess); each delegated component keeps its own fail-closed command
    allowlist.
  * Every step is fail-closed: a failing step stops the pipeline before any
    later step runs.
  * The only files written are the components' fixed outputs plus this runner's
    own ai_relay/tasks/relay_pipeline_status.md -- all under the gitignored
    ai_relay/tasks/ runtime dir.
  * It changes no trading / strategy / risk / order / broker / live /
    account-mode / readiness config or runtime.

Cost-safe by default: a bare invocation is a DRY-RUN (no key, no network). A real
OpenAI call happens only with an explicit --real flag AND an explicit
confirmation (typing exactly ``REAL`` at the prompt, or passing --yes-real for a
non-interactive billed run). Without confirmation, REAL mode fails closed before
any OpenAI call.

Run:  python ai_relay/relay_pipeline.py            (default DRY-RUN; no key, no net)
      python ai_relay/relay_pipeline.py --real      (real OpenAI; needs OPENAI_API_KEY;
                                                     prompts to type REAL to confirm)
      python ai_relay/relay_pipeline.py --yes-real  (real OpenAI, no prompt; BILLED)
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"
PIPELINE_STATUS = TASKS / "relay_pipeline_status.md"   # this runner's own output

# Existing components (all local; none reach Anthropic). Imported from the
# sibling ai_relay package directory.
sys.path.insert(0, str(BASE))
import verifier_summary as vs       # noqa: E402
import review_packet as rp          # noqa: E402
import openai_review as orv         # noqa: E402
import relay_consumer as rc         # noqa: E402
import claude_next_prompt as cnp    # noqa: E402


_VERDICT_RE = re.compile(r"##\s*Verdict:\s*(PASS|FAIL)", re.IGNORECASE)


def fail_closed(reason: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"RELAY-PIPELINE FAIL-CLOSED: {reason}")
    raise SystemExit(2)


# --------------------------------------------------------------------------- #
# REAL-mode confirmation guard (prevents accidental paid OpenAI usage)
# --------------------------------------------------------------------------- #
_CONFIRM_TOKEN = "REAL"
_CONFIRM_PROMPT = (
    "About to make a BILLED OpenAI API call. Type REAL (all caps) to confirm: "
)


def _stdin_is_interactive() -> bool:
    """True only if stdin is an interactive TTY. Patchable in tests."""
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (ValueError, OSError):  # pragma: no cover - defensive
        return False


def _prompt_confirmation() -> str:
    """Read one confirmation line from stdin. Patchable in tests."""
    return input(_CONFIRM_PROMPT)


def require_real_confirmation(*, yes_real: bool) -> None:
    """Fail closed unless the operator explicitly confirms a billed OpenAI call.

    Confirmation is satisfied by either the explicit --yes-real override or by
    typing exactly ``REAL`` at an interactive prompt. A non-interactive stdin,
    a missing answer, or any other answer fails closed *before* any OpenAI call.
    """
    if yes_real:
        print("--yes-real given: proceeding with a BILLED OpenAI API call.")
        return
    if not _stdin_is_interactive():
        fail_closed(
            "REAL mode needs interactive confirmation but stdin is not a TTY; "
            "no OpenAI call made (pass --yes-real to confirm a billed call "
            "non-interactively)"
        )
    try:
        answer = _prompt_confirmation()
    except EOFError:
        fail_closed("no confirmation received (EOF); no OpenAI call made")
    if answer.strip() != _CONFIRM_TOKEN:
        fail_closed(
            f"REAL confirmation not received (expected exactly {_CONFIRM_TOKEN!r}); "
            "no OpenAI call made"
        )


# --------------------------------------------------------------------------- #
# step results
# --------------------------------------------------------------------------- #
@dataclass
class StepResult:
    name: str
    ok: bool
    detail: str = ""
    verdict: Optional[str] = None       # consumer effective verdict (step 4)
    action: Optional[str] = None        # consumer recommended action (step 4)


@dataclass
class PipelineResult:
    steps: list[StepResult] = field(default_factory=list)
    effective_verdict: Optional[str] = None
    recommended_action: Optional[str] = None

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(s.ok for s in self.steps)


# --------------------------------------------------------------------------- #
# individual steps (each delegates to an existing component, fail-closed)
# --------------------------------------------------------------------------- #
def step_verifier_summary() -> StepResult:
    """Step 1: run the local verifier summary producer."""
    try:
        path = vs.generate()
    except SystemExit as exc:
        return StepResult("verifier_summary", False, f"fail-closed (exit={exc.code})")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    m = _VERDICT_RE.search(text)
    verdict = m.group(1).upper() if m else "UNKNOWN"
    ok = verdict == "PASS"
    return StepResult("verifier_summary", ok, f"verdict={verdict}")


def step_review_packet() -> StepResult:
    """Step 2: build the review packet, folding in the verifier summary."""
    try:
        path = rp.generate(verifier_summary_path=vs.SUMMARY)
    except SystemExit as exc:
        return StepResult("review_packet", False, f"fail-closed (exit={exc.code})")
    ok = path.exists()
    return StepResult("review_packet", ok, "packet written" if ok else "packet missing")


def step_openai_review(*, dry_run: bool, client: Optional[Any] = None) -> StepResult:
    """Step 3: send the packet to OpenAI (the ONLY OpenAI path), then guard it."""
    try:
        code = orv.run_review(dry_run=dry_run, guard=True, client=client)
    except SystemExit as exc:
        return StepResult("openai_review", False, f"fail-closed (exit={exc.code})")
    ok = code == 0
    return StepResult("openai_review", ok, "review written" if ok else f"rc={code}")


def step_relay_consumer() -> StepResult:
    """Step 4: classify the review locally and write the action summary."""
    try:
        text = rc.read_review()           # fail-closed if missing/empty
        analysis = rc.analyze(text)
        rc.produce()                       # writes relay_action_summary.md
    except SystemExit as exc:
        return StepResult("relay_consumer", False, f"fail-closed (exit={exc.code})")
    return StepResult(
        "relay_consumer",
        True,
        f"verdict={analysis.effective}",
        verdict=analysis.effective,
        action=analysis.recommended_action,
    )


def step_claude_next_prompt() -> StepResult:
    """Step 5: generate Claude Code's next-action prompt from the action summary.

    Delegates wholly to claude_next_prompt.py (no parsing/mapping duplicated
    here). That component returns rc=2 fail-closed if the summary is unreadable;
    we surface that as a step failure so the pipeline stops fail-closed.
    """
    try:
        path, rc = cnp.generate()
    except SystemExit as exc:
        return StepResult("claude_next_prompt", False, f"fail-closed (exit={exc.code})")
    ok = rc == 0 and path.exists()
    detail = f"prompt written ({path.name})" if ok else f"fail-closed (rc={rc})"
    return StepResult("claude_next_prompt", ok, detail)


# --------------------------------------------------------------------------- #
# final pipeline status (step 6)
# --------------------------------------------------------------------------- #
def render_status(result: PipelineResult, *, dry_run: bool,
                  generated_at: Optional[str] = None) -> str:
    stamp = generated_at or datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat(timespec="seconds")

    lines = [
        "# AI Relay — Pipeline Status",
        "",
        f"_Generated: {stamp}_  ",
        f"_Mode: {'DRY-RUN (no API call)' if dry_run else 'REAL (calls OpenAI, uses API credit)'}. "
        "Source: local ai_relay pipeline. No Anthropic, no network beyond the "
        "optional OpenAI review step._",
        "",
        f"**Overall: {'OK' if result.ok else 'FAILED'}**",
        f"**Effective verdict: {result.effective_verdict or '(not reached)'}**",
        f"**Recommended action: {result.recommended_action or '(not reached)'}**",
        "",
        "## Steps",
    ]
    for s in result.steps:
        lines.append(f"- [{'OK' if s.ok else 'FAIL'}] {s.name} — {s.detail}")
    if not result.ok:
        lines.append("")
        lines.append("_Pipeline stopped at the first failing step (fail-closed)._")
    lines.append("")
    return "\n".join(lines)


def write_status(result: PipelineResult, *, dry_run: bool,
                 generated_at: Optional[str] = None) -> Path:
    TASKS.mkdir(parents=True, exist_ok=True)
    PIPELINE_STATUS.write_text(
        render_status(result, dry_run=dry_run, generated_at=generated_at),
        encoding="utf-8",
    )
    return PIPELINE_STATUS


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #
def run_pipeline(
    *,
    dry_run: bool = False,
    openai_client: Optional[Any] = None,
    generated_at: Optional[str] = None,
) -> PipelineResult:
    """Run steps 1-5 in order, stopping at the first failure, then write step 6.

    Returns a PipelineResult; never raises for a step failure (the failure is
    recorded and later steps are skipped). main() maps a non-ok result to a
    non-zero exit so callers still fail closed.
    """
    result = PipelineResult()

    # Steps 1, 2, 4, 5 take no args; step 3 needs the mode/client. Run in order
    # and stop the moment one is not ok.
    s1 = step_verifier_summary()
    result.steps.append(s1)
    if s1.ok:
        s2 = step_review_packet()
        result.steps.append(s2)
        if s2.ok:
            s3 = step_openai_review(dry_run=dry_run, client=openai_client)
            result.steps.append(s3)
            if s3.ok:
                s4 = step_relay_consumer()
                result.steps.append(s4)
                if s4.ok:
                    result.effective_verdict = s4.verdict
                    result.recommended_action = s4.action
                    s5 = step_claude_next_prompt()
                    result.steps.append(s5)

    write_status(result, dry_run=dry_run, generated_at=generated_at)
    return result


def print_summary(result: PipelineResult, *, dry_run: bool) -> None:
    by_name = {s.name: s for s in result.steps}

    def line(label: str, name: str) -> str:
        s = by_name.get(name)
        if s is None:
            return f"  {label:<18} (not reached)"
        return f"  {label:<18} {'OK' if s.ok else 'FAIL'} — {s.detail}"

    print("=" * 72)
    print(f" AI RELAY PIPELINE — {'DRY-RUN' if dry_run else 'REAL'}")
    print("=" * 72)
    print(line("verifier summary:", "verifier_summary"))
    print(line("packet generation:", "review_packet"))
    print(line("OpenAI review:", "openai_review"))
    print(f"  {'effective verdict:':<18} {result.effective_verdict or '(not reached)'}")
    print(f"  {'recommended action:':<18} {result.recommended_action or '(not reached)'}")
    print(line("Claude next prompt:", "claude_next_prompt"))
    print("=" * 72)
    print(f"  OVERALL: {'OK' if result.ok else 'FAILED'}")
    print(f"  status file: {PIPELINE_STATUS}")
    print("=" * 72)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the local AI relay pipeline (verifier summary -> packet -> "
        "OpenAI review -> consumer -> status). Defaults to a free DRY-RUN; pass "
        "--real to actually call OpenAI."
    )
    parser.add_argument(
        "--real",
        action="store_true",
        help="actually call OpenAI (uses OpenAI API credit; requires OPENAI_API_KEY)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="explicit dry-run (this is the default): no API key, no network",
    )
    parser.add_argument(
        "--yes-real",
        action="store_true",
        help="skip the interactive REAL confirmation and proceed with a BILLED "
        "OpenAI API call (explicit, non-interactive override; implies --real)",
    )
    args = parser.parse_args(argv)

    # --yes-real is an explicit confirmation, so it implies --real.
    real = args.real or args.yes_real

    # Cost-safe by default: only an explicit --real performs a real OpenAI call.
    # The two flags are mutually exclusive so intent is never ambiguous.
    if real and args.dry_run:
        fail_closed("--real/--yes-real and --dry-run are mutually exclusive; pass at most one")

    dry_run = not real

    # Guard against accidental paid usage: REAL mode needs explicit confirmation
    # BEFORE any step runs, so no OpenAI call can happen without it.
    if not dry_run:
        require_real_confirmation(yes_real=args.yes_real)

    result = run_pipeline(dry_run=dry_run)
    print_summary(result, dry_run=dry_run)
    return 0 if result.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
