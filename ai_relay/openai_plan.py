"""
OpenAI auto-plan generator for the AI relay subsystem.

This is the planning counterpart to ``ai_relay/openai_review.py``. Where the
review sender asks OpenAI to *judge* a finished change, this asks OpenAI to
*propose the single next smallest safe task* for Claude Code to implement. It
turns the existing local review packet (``ai_relay/tasks/review_packet.md``)
into a concrete, bounded Claude-Code next-prompt
(``ai_relay/tasks/openai_plan.md``) — the OpenAI-powered alternative to the
deterministic, local ``claude_next_prompt.py``.

OpenAI never edits the repo and never widens what Claude may touch. It only
proposes a task and a candidate file list; this script then **validates every
proposed file with the local, deterministic ``escalation_policy`` classifier**
and fails closed unless *every* file is GREEN (verifier/test/docs/ai_relay
tooling). The rendered ``Allowed files:`` section therefore can never authorise
a trading / config / risk / live / order / broker / readiness / secret path,
even if the model proposes one.

Hard safety rules (mirror openai_review.py / api_bridge.py discipline):
  * No network and no API keys in --dry-run mode; the OpenAI SDK is imported
    lazily only when a real client is built, so the verifier exercises the full
    control flow with mocks and zero network.
  * Real mode requires OPENAI_API_KEY from the environment (nothing hardcoded).
  * Anthropic is never imported, called, or required, and its key is not read.
  * The ONLY input read is ai_relay/tasks/review_packet.md (fail-closed if it is
    missing or empty).
  * The ONLY file written is ai_relay/tasks/openai_plan.md (a gitignored runtime
    artifact). It never writes claude_next_prompt.md itself — promoting the plan
    into the runner's next prompt is the daemon's explicit, separate step.
  * Every proposed file must anchor to a real, in-tree location (a path that
    only *looks* GREEN but does not exist anywhere — an invented module, a
    typo'd verifier, an out-of-tree/traversal path — is a hallucinated target
    and fails closed before classification) AND classify GREEN via
    escalation_policy; any YELLOW/RED proposal (or an empty file list) fails
    closed and no plan is written.
  * The ONLY shell command this script may run is the existing local
    ``python ai_relay/safety_guard.py <plan>``. Anything else fails closed.
  * It never runs git add / commit / push and never touches trading / strategy /
    risk / live / order / broker / account-mode / readiness config or runtime.
  * A pre-existing STOP.lock blocks the whole run (human approval required).

Run:  python ai_relay/openai_plan.py --dry-run   (no key, no network)
      python ai_relay/openai_plan.py              (real; needs OPENAI_API_KEY)
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"
STOP_LOCK = BASE / "STOP.lock"
SAFETY_GUARD = BASE / "safety_guard.py"

PACKET = TASKS / "review_packet.md"              # the ONLY input read
PLAN = TASKS / "openai_plan.md"                  # the ONLY file written

# The deterministic, local path classifier is the safety backbone of the plan:
# OpenAI may only *propose*, this decides what is actually allowed.
sys.path.insert(0, str(BASE))
import escalation_policy as ep  # noqa: E402

# Keep proposed task lists small and reviewable.
MAX_PLAN_FILES = 6


# The small, explicit planning contract sent to OpenAI. The model proposes; the
# local escalation_policy disposes. Keep this terse and lane-bound.
SYSTEM_MSG = (
    "You are an external planner (OpenAI) for a live stock-trading bot. Claude "
    "Code is the implementer; you only propose the single next smallest safe "
    "task. NEVER propose changes to trading config, risk, sizing, live/account "
    "mode, order routing, submit/cancel/replace, broker, readiness gates, or any "
    "runtime state / journal / report artifact. Only propose work on ai_relay "
    "tooling, its verifiers (verify_*.py), tests, and documentation (*.md)."
)

PROMPT_INSTRUCTIONS = (
    "Read the LOCAL review packet below describing the current repo state and "
    "propose the SINGLE next smallest GREEN task that advances the AI relay "
    "subsystem. Reply with EXACTLY this format and nothing else:\n"
    "TASK: <one concrete sentence describing the next smallest task>\n"
    "RATIONALE: <one or two sentences>\n"
    "FILES:\n"
    "- <relative path the task will touch>\n"
    f"List 1-{MAX_PLAN_FILES} files; only ai_relay tooling, verify_*.py, tests, "
    "or *.md docs. Use real repo-relative paths: an existing file to edit, or a "
    "new file inside an existing directory. Do NOT invent directories or modules.\n"
)

# Canned plan used by --dry-run. Must NOT contain any pattern that
# ai_relay/safety_guard.py blocks, and must propose only GREEN files, so the
# verifier exercises the full control flow with zero network.
_DRY_RUN_PLAN = (
    "TASK: Add a short usage note documenting the relay daemon's modes to "
    "ai_relay/README.md.\n"
    "RATIONALE: Keep the relay documentation in sync with the daemon flags; this "
    "is docs-only and has no runtime impact.\n"
    "FILES:\n"
    "- ai_relay/README.md\n"
)


# --------------------------------------------------------------------------- #
# fail-closed helpers
# --------------------------------------------------------------------------- #
def fail_closed(reason: str) -> NoReturn:
    print(f"OPENAI-PLAN FAIL-CLOSED: {reason}")
    raise SystemExit(2)


def ensure_not_stopped() -> None:
    """A pre-existing STOP.lock requires human approval; block the run."""
    if STOP_LOCK.exists():
        print(f"STOP.lock exists: {STOP_LOCK}")
        print("Human approval required. Delete STOP.lock only after review.")
        raise SystemExit(2)


def require_openai_key(dry_run: bool) -> None:
    """Real mode requires OPENAI_API_KEY. Anthropic is never required."""
    if dry_run:
        return
    if not os.environ.get("OPENAI_API_KEY"):
        fail_closed("Missing required env var: OPENAI_API_KEY")


# --------------------------------------------------------------------------- #
# input: read ONLY the local review packet (fail-closed when absent/empty)
# --------------------------------------------------------------------------- #
def read_packet() -> str:
    if not PACKET.exists() or not PACKET.is_file():
        fail_closed(
            f"Review packet not found: {PACKET}. Run review_packet.py first."
        )
    text = PACKET.read_text(encoding="utf-8")
    if not text.strip():
        fail_closed(f"Review packet is empty: {PACKET}")
    return text


def build_prompt(packet_text: str) -> str:
    return (
        PROMPT_INSTRUCTIONS
        + "\n--- BEGIN REVIEW PACKET ---\n"
        + packet_text
        + "\n--- END REVIEW PACKET ---\n"
    )


# --------------------------------------------------------------------------- #
# OpenAI client (official SDK, imported lazily / no network at import time)
# --------------------------------------------------------------------------- #
def build_openai_client() -> Any:
    try:
        import openai
    except ImportError:  # pragma: no cover - environment dependent
        fail_closed("openai SDK not installed (pip install openai)")

    return openai.OpenAI(api_key=os.environ["OPENAI_API_KEY"])


def call_openai(prompt: str, *, dry_run: bool, client: Any) -> str:
    if dry_run:
        return _DRY_RUN_PLAN

    model = os.environ.get("AI_RELAY_OPENAI_MODEL", "gpt-4o-mini")
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_MSG},
            {"role": "user", "content": prompt},
        ],
    )
    return (resp.choices[0].message.content or "").strip()


# --------------------------------------------------------------------------- #
# parse + validate the model's proposal (the model proposes, policy disposes)
# --------------------------------------------------------------------------- #
def _strip_path_token(raw: str) -> str:
    """Normalise a single bullet into a bare relative path (drop backticks/etc.)."""
    tok = raw.strip().lstrip("-*+ ").strip()
    tok = tok.strip("`").strip()
    # keep only the first whitespace-delimited token (a path, not prose)
    if tok:
        tok = tok.split()[0]
    return tok.replace("\\", "/").strip().strip(",;")


def parse_plan(raw: str) -> tuple[str, str, list[str]]:
    """Pull TASK / RATIONALE / FILES out of the model's structured reply."""
    task = ""
    rationale = ""
    files: list[str] = []
    in_files = False

    for line in raw.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("task:"):
            task = stripped.split(":", 1)[1].strip()
            in_files = False
        elif low.startswith("rationale:"):
            rationale = stripped.split(":", 1)[1].strip()
            in_files = False
        elif low.startswith("files:"):
            in_files = True
            after = stripped.split(":", 1)[1].strip()
            if after:                               # tolerate inline file list
                for piece in re.split(r"[,\s]+", after):
                    tok = _strip_path_token(piece)
                    if tok:
                        files.append(tok)
        elif in_files and re.match(r"^[-*+]\s+", stripped):
            tok = _strip_path_token(stripped)
            if tok:
                files.append(tok)
        elif in_files and not stripped:
            continue
        elif in_files:
            in_files = False                        # any non-bullet line ends FILES

    # de-dupe, preserve order
    seen: set[str] = set()
    ordered: list[str] = []
    for f in files:
        if f and f not in seen:
            seen.add(f)
            ordered.append(f)
    return task, rationale, ordered


def _anchor_reason(rel: str) -> Optional[str]:
    """Return a rejection reason if ``rel`` is not a real, contained repo target.

    The escalation_policy classifies a path by its *shape* (a name that looks
    like an ai_relay tool / verifier / doc), which a model can satisfy with a
    target that does not exist anywhere in the tree. This anchors each proposed
    path to the actual repository so a hallucinated location cannot pass:

      * it must be a repo-relative path (no absolute / drive-letter / UNC path
        and no leading slash);
      * it must not climb out of the tree with ``..`` segments and, once
        resolved, must stay inside REPO_ROOT;
      * it must not point at an existing directory (a target is a file); and
      * it must either already exist as a file (a real edit target) or land in
        a directory that already exists (a plausible new file in a real place).

    A new file in a real directory is allowed — that is a legitimate GREEN task
    (e.g. a new verifier or doc) — but an invented directory tree or a typo'd
    path that resolves nowhere is refused.
    """
    if not rel:
        return "empty path"
    if rel.startswith("/") or rel.startswith("\\"):
        return "absolute path (not repo-relative)"
    if re.match(r"^[A-Za-z]:", rel) or rel.startswith("//"):
        return "drive-letter / UNC path (not repo-relative)"
    if any(seg == ".." for seg in rel.split("/")):
        return "path traversal ('..') is not allowed"

    repo = REPO_ROOT.resolve()
    candidate = (REPO_ROOT / rel).resolve()
    if not candidate.is_relative_to(repo):
        return "path escapes the repository root"
    if candidate.is_dir():
        return "target is an existing directory, not a file"
    if candidate.exists():
        return None                                # real existing file: valid edit target
    if not candidate.parent.is_dir():
        return "target directory does not exist in the repo (hallucinated location)"
    return None                                    # new file in a real directory: allowed


def validate_repo_targets(files: list[str]) -> None:
    """Fail closed unless every proposed path anchors to a real repo location.

    Runs before the escalation_policy GREEN gate: a path that merely *looks*
    GREEN but does not correspond to anything in the tree (an invented module,
    a typo'd verifier, an out-of-tree path) is a hallucinated target and refuses
    the whole plan before it can be classified or rendered.
    """
    offenders = [(f, reason) for f in files if (reason := _anchor_reason(f))]
    if offenders:
        print("[openai-plan] proposed hallucinated/out-of-tree targets; refusing the plan:")
        for f, reason in offenders:
            print(f"  - {f} — {reason}")
        fail_closed("at least one proposed file is not a real repo target")


def validate_files(files: list[str]) -> list[str]:
    """Fail closed unless every proposed file classifies GREEN.

    This is the hard gate: OpenAI's free-text file list is never trusted. Each
    path is first anchored to a real repo location (``validate_repo_targets``)
    so a hallucinated target cannot slip through, then run through the
    deterministic local escalation_policy; a single non-GREEN (or an empty list,
    or too many files) refuses the whole plan.
    """
    if not files:
        fail_closed("model proposed no files to change; cannot build a plan")
    if len(files) > MAX_PLAN_FILES:
        fail_closed(
            f"model proposed {len(files)} files (cap {MAX_PLAN_FILES}); "
            "refusing an over-broad plan"
        )

    validate_repo_targets(files)                   # fail-closed on any hallucinated target

    classification = ep.classify(files)
    offenders = [f for f in classification.findings if f.level != ep.GREEN]
    if offenders:
        print("[openai-plan] proposed non-GREEN files; refusing the plan:")
        for f in offenders:
            print(f"  - [{f.level}] {f.subject} — {f.reason}")
        fail_closed("at least one proposed file is not GREEN")
    return files


# --------------------------------------------------------------------------- #
# render the validated plan as a Claude-Code next prompt
# --------------------------------------------------------------------------- #
_STANDING = (
    "- Do NOT modify trading runtime, config, risk, order, broker, live, "
    "account, or readiness behavior.\n"
    "- Do NOT push; a GREEN verdict authorises a local commit only."
)


def render_plan(task: str, rationale: str, files: list[str],
                *, generated_at: Optional[str] = None) -> str:
    stamp = generated_at or datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat(timespec="seconds")

    instruction = task.strip() or (
        "Continue with the next smallest GREEN task in the AI relay subsystem only."
    )
    lines = [
        "# Claude Code — Next Action (OpenAI auto-plan; local only)",
        "",
        f"_Generated: {stamp}_  ",
        "_Source: ai_relay/tasks/review_packet.md via OpenAI. "
        "No Anthropic call; file list validated locally by escalation_policy._",
        "",
        "Relay verdict: GREEN — recommended action: PROCEED (OpenAI-proposed task).",
        "",
        "## Instruction",
        instruction,
    ]
    if rationale.strip():
        lines += ["", f"Rationale: {rationale.strip()}"]
    lines += [
        "",
        "Keep the change minimal and self-contained. After implementing, run the "
        "verifier suite and run_analysis, then make a local commit only.",
        "",
        "## Allowed files:",
    ]
    lines += [f"- {f}" for f in files]
    lines += [
        "",
        "## Standing constraints",
        _STANDING,
        "",
    ]
    return "\n".join(lines)


def write_plan(text: str) -> Path:
    TASKS.mkdir(parents=True, exist_ok=True)
    PLAN.write_text(text, encoding="utf-8")
    return PLAN


# --------------------------------------------------------------------------- #
# post-handoff safety guard (the ONLY shell command permitted)
# --------------------------------------------------------------------------- #
def _is_allowed(cmd: list[str]) -> bool:
    """Only ``python ai_relay/safety_guard.py <target>`` is permitted."""
    return (
        len(cmd) >= 2
        and Path(cmd[0]) == Path(sys.executable)
        and str(cmd[1]).endswith("safety_guard.py")
    )


def _raw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Thin indirection around subprocess.run so tests can record/replace it."""
    return subprocess.run(cmd, **kwargs)


def run_safety_guard(target: Path) -> int:
    """Run the existing local safety guard over ``target``; return its rc.

    The guard is read-only with respect to source; on a risky hit it writes
    ai_relay/STOP.lock and exits non-zero, which we surface to the caller.
    """
    cmd = [sys.executable, str(SAFETY_GUARD), str(target)]
    if not _is_allowed(cmd):
        fail_closed(f"Refusing to run disallowed command: {cmd}")

    cp = _raw_run(cmd, cwd=str(REPO_ROOT), text=True, capture_output=True)
    if cp.stdout:
        print(cp.stdout, end="" if cp.stdout.endswith("\n") else "\n")
    if cp.stderr:
        print(cp.stderr, end="" if cp.stderr.endswith("\n") else "\n")
    return cp.returncode


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #
def run_plan(
    *,
    dry_run: bool = False,
    guard: bool = True,
    client: Optional[Any] = None,
) -> int:
    """Read the packet, ask OpenAI for a task, validate, render, then guard it.

    Returns 0 on a clean run. Hard failures (missing packet, missing key, a
    non-GREEN proposed file, a disallowed command, a guard STOP) raise SystemExit
    with a non-zero code and write no (or a then-rejected) plan.
    """
    ensure_not_stopped()
    require_openai_key(dry_run)

    packet_text = read_packet()
    prompt = build_prompt(packet_text)

    if not dry_run:
        client = client or build_openai_client()

    raw = call_openai(prompt, dry_run=dry_run, client=client)
    task, rationale, proposed = parse_plan(raw)
    files = validate_files(proposed)               # fail-closed on any non-GREEN
    plan_text = render_plan(task, rationale, files)
    path = write_plan(plan_text)

    print("=" * 72)
    print(" AI RELAY OPENAI AUTO-PLAN")
    print(f"   mode:   {'DRY-RUN (no API call)' if dry_run else 'LIVE'}")
    print(f"   input:  {PACKET}")
    print(f"   output: {path}")
    print(f"   files:  {', '.join(files)}")
    print("=" * 72)

    if guard:
        rc = run_safety_guard(path)
        if rc != 0:
            fail_closed(
                f"safety guard flagged the OpenAI plan (rc={rc}); "
                "plan NOT accepted"
            )

    print(f"OpenAI plan written: {path}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ask OpenAI to propose the next smallest GREEN relay task and "
        "write it as a validated Claude-Code next prompt."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="prove the flow with no API key and no network",
    )
    parser.add_argument(
        "--no-guard",
        action="store_true",
        help="skip the post-handoff local safety guard (not recommended)",
    )
    args = parser.parse_args(argv)

    return run_plan(dry_run=args.dry_run, guard=not args.no_guard)


if __name__ == "__main__":
    raise SystemExit(main())
