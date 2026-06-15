"""
Bounded autonomous Claude-Code <-> OpenAI-review runner for the AI relay.

This is the actual automation step: it feeds the generated
``ai_relay/tasks/claude_next_prompt.md`` back into the Claude Code CLI
*non-interactively*, then re-evaluates the repo with the existing relay tooling,
and loops a small, hard-capped number of times — so the operator no longer has to
copy/paste Claude <-> ChatGPT messages by hand.

It is deliberately conservative:

  * **Capability-gated.** It first inspects ``claude --help`` and only proceeds if
    a non-interactive mode (``--print`` / ``--prompt`` / ``-p``) actually exists.
    If not, it fails closed and reports the missing capability — it never fakes
    automation.
  * **Edit-capable but never permission-skipping.** The Claude run uses a safe,
    edit-capable permission mode (default ``acceptEdits``; ``default`` and ``plan``
    are the only other choices) so Claude can actually modify the repo
    non-interactively. It never uses a permission-skipping mode of any kind.
  * **No-op detection.** After Claude returns, the runner compares git state
    before vs after. If Claude exits 0 but produced no working-tree change and no
    new local commit, the run is a false success: it fails closed (the relay
    pipeline's GREEN verdict is never accepted on a no-op). Claude's stdout/stderr
    are always written under ``ai_relay/tasks/`` and a safe tail is printed on
    failure.
  * **Changed-file policy.** Before any verifier/analysis/pipeline runs, the
    runner inspects the files Claude changed (``git status --untracked-files=all``
    + ``git diff --name-only``, including any new commit) and enforces the
    prompt's policy: an ``Allowed files:`` allow-list (every change must match it)
    and an optional ``Forbidden:`` deny-list (always wins). Untracked files are
    enumerated individually (``-uall``) so a newly created untracked *directory*
    cannot collapse to a single ``dir/`` entry and hide the files inside it from
    the ``Forbidden`` deny-list (or wrongly satisfy an ``Allowed`` directory
    entry); any directory-style entry that still reaches the policy fails closed.
    With no ``Allowed files:`` section it is conservative — only relay runtime
    artifacts under ``ai_relay/tasks/`` are tolerated, otherwise it fails closed
    and requires an explicit allow-list. It prints the changed files and the
    violation reason and never auto-restores files.
  * **Bounded.** ``--max-iterations`` defaults to 1 and is hard-capped at
    ``MAX_ITER_CAP`` (a larger value is clamped, ``< 1`` fails closed); the loop
    can never run indefinitely.
  * **Cost-safe.** The relay review runs in DRY-RUN by default (no OpenAI credit).
    A real review requires the explicit ``--real-review`` flag, which is mapped to
    the relay pipeline's own ``--yes-real`` confirmation override (the existing
    REAL safety behaviour), so real spend is always explicit.
  * **Strict subprocess allowlist.** The ONLY commands it may run are: the Claude
    non-interactive command, the repo ``verify_*.py`` scripts, ``run_analysis.py``,
    the existing ``ai_relay`` pipeline/operator commands, and read-only
    ``git status``/``diff``/``log``. Anything else fails closed. It runs no
    arbitrary shell, and it never runs ``git add``/``commit``/``push`` itself
    (any commit is performed by Claude inside its own run, per the prompt).
  * **Fail-closed everywhere.** A dirty/unexpected git status, a present STOP.lock,
    a failed verifier or analysis, a missing/empty next prompt, a missing Claude
    CLI, or an unsupported non-interactive mode all stop the run with a non-zero
    exit. A YELLOW/HOLD verdict stops and asks the operator; a RED/ESCALATE
    verdict or a STOP.lock is a hard stop.
  * It never calls the Anthropic API and reads no Anthropic key for auth (the
    Claude Code CLI uses your Claude Code Pro session, not the API). To keep it on
    subscription/session auth it **strips the Anthropic API-auth env vars**
    (``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN`` / ``ANTHROPIC_BASE_URL``)
    from the Claude child process by default — otherwise an inherited key routes
    Claude to API-credit billing ("Credit balance is too low"). Pass
    ``--allow-claude-api-env`` to opt back in. It prints no secret values, never
    pushes, and changes no trading / config / risk / order / broker / live /
    account / readiness behaviour.

The Claude CLI command is resolved Windows-safely (shell=False everywhere):
``--claude-cmd`` > ``AI_RELAY_CLAUDE_CMD`` > a Windows auto-detect that prefers
``claude.cmd`` / ``claude.exe`` / ``claude.bat`` over a bare ``claude`` (and never
auto-selects a ``claude.ps1`` shim) > the default ``claude``. A configured-but-
missing command fails closed with the exact attempted command/path.

Run:  python ai_relay/autonomous_runner.py                       (DRY-RUN, 1 iter)
      python ai_relay/autonomous_runner.py --max-iterations 3    (DRY-RUN, up to 3)
      python ai_relay/autonomous_runner.py --real-review         (billed relay review)
      python ai_relay/autonomous_runner.py --claude-cmd claude.cmd   (explicit CLI)
      python ai_relay/autonomous_runner.py --claude-permission-mode plan  (no edits)
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, NoReturn, Optional


BASE = Path(__file__).resolve().parent          # .../ai_relay
REPO_ROOT = BASE.parent                          # repo root
TASKS = BASE / "tasks"

NEXT_PROMPT = TASKS / "claude_next_prompt.md"    # the only relay file read here
STOP_LOCK = BASE / "STOP.lock"
PIPELINE = BASE / "relay_pipeline.py"
OPERATOR = BASE / "relay_operator.py"
RUN_ANALYSIS = "run_analysis.py"

# Claude's raw stdout/stderr from the last non-interactive run, written under the
# gitignored tasks dir so the operator can inspect a no-op / failed run in full.
CLAUDE_STDOUT_LOG = TASKS / "claude_last_run_stdout.txt"
CLAUDE_STDERR_LOG = TASKS / "claude_last_run_stderr.txt"
LOG_TAIL_LINES = 20

# The Claude Code CLI command. Overridable for unusual installs, but never an
# arbitrary command: only its --help and non-interactive modes are allowlisted.
# The active command is resolved in main() (see resolve_claude_command) following
# the precedence  --claude-cmd > AI_RELAY_CLAUDE_CMD > Windows auto-detect >
# DEFAULT_CLAUDE_CMD.  CLAUDE_BIN holds the *currently selected* command and the
# allowlist keys off it, so it must be set before any subprocess is launched.
DEFAULT_CLAUDE_CMD = "claude"
CLAUDE_CMD_ENV = "AI_RELAY_CLAUDE_CMD"
CLAUDE_BIN = DEFAULT_CLAUDE_CMD

# On Windows a bare `claude` is not directly executable by CreateProcess (it is a
# shell shim) and `claude.ps1` needs PowerShell, so subprocess.run (shell=False)
# cannot launch either.  Prefer the real executable launchers, in this order; a
# `.ps1` shim is never auto-selected (it may only be chosen if explicitly given).
WINDOWS_CLAUDE_CANDIDATES = ("claude.cmd", "claude.exe", "claude.bat", "claude")

NONINTERACTIVE_FLAGS = ("--print", "--prompt", "-p")

# Edit-capable Claude permission modes the runner may select. This is a strict
# whitelist: only these three are ever passed, so no permission-skipping mode can
# be selected by the runner (the unsafe modes are simply never in this list).
PERMISSION_MODE_FLAG = "--permission-mode"
ALLOWED_PERMISSION_MODES = ("acceptEdits", "default", "plan")
DEFAULT_PERMISSION_MODE = "acceptEdits"

# Anthropic API-auth environment variables. If these leak into the Claude Code
# child process it routes to API-credit billing ("Credit balance is too low")
# instead of your Claude subscription/session. They are stripped from the Claude
# child env by default; only their *names* are referenced here — the values are
# never read for use and never printed. Opt back in with --allow-claude-api-env.
CLAUDE_API_AUTH_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
)

MAX_ITER_CAP = 3
DEFAULT_ITERATIONS = 1

# Only this pipeline flag may ever be appended (the explicit billed override).
ALLOWED_PIPELINE_FLAGS = {"--yes-real"}
# Only this operator subcommand is used.
ALLOWED_OPERATOR_ARGS = ["show-next"]


def fail_closed(reason: str) -> NoReturn:
    print(f"AUTONOMOUS-RUNNER FAIL-CLOSED: {reason}")
    raise SystemExit(2)


# --------------------------------------------------------------------------- #
# Windows-safe Claude CLI resolution (no shell, never a .ps1 auto-pick)
# --------------------------------------------------------------------------- #
def _command_exists(cmd: str, *, which: Callable[[str], Optional[str]] = shutil.which) -> bool:
    """True if `cmd` is a runnable command/path, checked without any shell.

    A value containing a path separator (or an absolute path) is treated as an
    explicit filesystem path and must point at an existing file; a bare name is
    looked up on PATH via ``which``.
    """
    if not cmd:
        return False
    has_sep = (os.sep in cmd) or (bool(os.altsep) and os.altsep in cmd)
    if has_sep or os.path.isabs(cmd):
        return Path(cmd).is_file()
    return which(cmd) is not None


def resolve_claude_command(
    configured: Optional[str] = None,
    *,
    is_windows: Optional[bool] = None,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> str:
    """Resolve the Claude CLI command to launch (shell=False everywhere).

    Precedence (the caller folds --claude-cmd / AI_RELAY_CLAUDE_CMD into
    ``configured``):

      1/2. an explicitly configured command/path  — used verbatim, but it must
           actually exist, else we fail closed with the exact attempted value;
      3.   on Windows, the first existing Windows-safe candidate
           (``claude.cmd`` > ``claude.exe`` > ``claude.bat`` > ``claude``); a
           ``.ps1`` shim is never auto-selected;
      4.   otherwise the plain default command (``claude``).
    """
    if is_windows is None:
        is_windows = os.name == "nt"

    if configured:
        if not _command_exists(configured, which=which):
            fail_closed(f"configured Claude command not found: {configured}")
        return configured

    if is_windows:
        for cand in WINDOWS_CLAUDE_CANDIDATES:
            found = which(cand)
            if found and not found.lower().endswith(".ps1"):
                return found

    return DEFAULT_CLAUDE_CMD


def select_claude_command(
    cli_value: Optional[str],
    *,
    env: Optional[dict] = None,
    is_windows: Optional[bool] = None,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> str:
    """Fold the CLI flag and env var into ``resolve_claude_command``'s precedence."""
    environ = os.environ if env is None else env
    configured = cli_value or environ.get(CLAUDE_CMD_ENV) or None
    return resolve_claude_command(configured, is_windows=is_windows, which=which)


# --------------------------------------------------------------------------- #
# strict subprocess allowlist
# --------------------------------------------------------------------------- #
def _is_python(exe: str) -> bool:
    return exe == sys.executable or os.path.basename(exe).lower().startswith("python")


def _is_root_script(name: str) -> bool:
    if "/" in name or "\\" in name or ".." in name:
        return False
    return name == RUN_ANALYSIS or (name.startswith("verify_") and name.endswith(".py"))


def _is_ai_relay_call(cmd: list[str]) -> bool:
    if len(cmd) < 2:
        return False
    script = cmd[1]
    if script == str(PIPELINE):
        return all(arg in ALLOWED_PIPELINE_FLAGS for arg in cmd[2:])
    if script == str(OPERATOR):
        return cmd[2:] == ALLOWED_OPERATOR_ARGS
    return False


def _is_claude(cmd: list[str]) -> bool:
    if not cmd or cmd[0] != CLAUDE_BIN:
        return False
    if cmd[1:] == ["--help"]:
        return True
    # non-interactive form: [bin, <flag>, *options, <prompt>]
    if len(cmd) < 3 or cmd[1] not in NONINTERACTIVE_FLAGS:
        return False
    options = cmd[2:-1]  # everything between the flag and the trailing prompt
    if not options:
        return True
    # the only option ever permitted is a safe, whitelisted --permission-mode.
    return (
        len(options) == 2
        and options[0] == PERMISSION_MODE_FLAG
        and options[1] in ALLOWED_PERMISSION_MODES
    )


def _is_git_readonly(cmd: list[str]) -> bool:
    return len(cmd) >= 2 and cmd[0] == "git" and cmd[1] in {"status", "diff", "log"}


def _is_allowed(cmd: list[str]) -> bool:
    if _is_claude(cmd):
        return True
    if _is_git_readonly(cmd):
        return True
    if cmd and _is_python(cmd[0]) and len(cmd) >= 2:
        if _is_ai_relay_call(cmd):
            return True
        if _is_root_script(cmd[1]) and len(cmd) == 2:
            return True
    return False


def _raw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Thin indirection around subprocess.run so tests can record/replace it."""
    return subprocess.run(cmd, **kwargs)


def _run(cmd: list[str], *, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    """Run an allowlisted command from the repo root, capturing text output.

    ``env`` overrides the child environment (used to launch Claude Code with the
    Anthropic API-auth variables stripped); the default inherits the full env.
    """
    if not _is_allowed(cmd):
        fail_closed(f"refusing to run disallowed command: {cmd[0] if cmd else cmd!r}")
    try:
        return _raw_run(
            cmd,
            cwd=str(REPO_ROOT),
            text=True,
            capture_output=True,
            env=os.environ.copy() if env is None else env,
        )
    except FileNotFoundError:
        fail_closed(f"command not found: {cmd[0]}")


# --------------------------------------------------------------------------- #
# Claude Code non-interactive capability detection
# --------------------------------------------------------------------------- #
def _noninteractive_flag(help_text: str) -> Optional[str]:
    low = help_text.lower()
    if "--print" in low:
        return "--print"
    if "--prompt" in low:
        return "--prompt"
    if re.search(r"(^|\s)-p(\s|,|$)", low):
        return "-p"
    return None


def build_claude_env(*, allow_api_env: bool = False) -> dict:
    """Return the child environment for the Claude Code subprocess.

    By default the Anthropic API-auth variables are removed so Claude Code uses
    your Claude subscription/session auth rather than API-credit billing. Only the
    stripped variable *names* are printed — never any value. Pass
    ``allow_api_env=True`` (the --allow-claude-api-env flag) to keep them.
    """
    env = os.environ.copy()
    if allow_api_env:
        return env
    stripped = [name for name in CLAUDE_API_AUTH_ENV_VARS if name in env]
    for name in stripped:
        env.pop(name, None)          # value discarded, never read for use or printed
    if stripped:
        print(
            "Claude subprocess env: stripped " + ", ".join(stripped)
            + " (preferring Claude subscription/session auth; "
            "use --allow-claude-api-env to keep them)"
        )
    return env


def detect_claude_noninteractive(*, env: Optional[dict] = None) -> str:
    """Return a supported non-interactive flag, or fail closed (never fake it)."""
    cp = _run([CLAUDE_BIN, "--help"], env=env)
    if cp.returncode != 0:
        fail_closed("`claude --help` failed; Claude Code CLI unavailable")
    flag = _noninteractive_flag(cp.stdout or "")
    if flag is None:
        fail_closed(
            "Claude Code CLI exposes no supported non-interactive mode "
            "(no --print/--prompt/-p in --help); refusing to fake automation"
        )
    print(f"Claude Code non-interactive mode detected: {flag}")
    return flag


# --------------------------------------------------------------------------- #
# per-step actions (all via the allowlist)
# --------------------------------------------------------------------------- #
def ensure_no_stop_lock() -> None:
    if STOP_LOCK.exists():
        fail_closed("STOP.lock present — hard stop; human approval required")


def git_status_short() -> str:
    """Return the porcelain working-tree status (fail closed if git errors)."""
    cp = _run(["git", "status", "--short"])
    if cp.returncode != 0:
        fail_closed("`git status` failed")
    return (cp.stdout or "").strip()


def git_head() -> str:
    """Return the current HEAD commit sha, or '' if it cannot be read."""
    cp = _run(["git", "log", "-1", "--format=%H"])
    if cp.returncode != 0:
        return ""
    return (cp.stdout or "").strip()


def ensure_clean_git() -> None:
    dirty = git_status_short()
    if dirty:
        fail_closed("unexpected dirty git status before iteration:\n" + dirty)


def read_next_prompt() -> str:
    if not (NEXT_PROMPT.exists() and NEXT_PROMPT.is_file()):
        fail_closed("claude_next_prompt.md missing; run the relay pipeline first")
    text = NEXT_PROMPT.read_text(encoding="utf-8")
    if not text.strip():
        fail_closed("claude_next_prompt.md is empty")
    return text


def _tail(text: str, n: int = LOG_TAIL_LINES) -> str:
    lines = (text or "").splitlines()
    return "\n".join(lines[-n:])


def _write_claude_logs(cp: subprocess.CompletedProcess) -> None:
    """Persist Claude's full stdout/stderr under the gitignored tasks dir."""
    TASKS.mkdir(parents=True, exist_ok=True)
    CLAUDE_STDOUT_LOG.write_text(cp.stdout or "", encoding="utf-8")
    CLAUDE_STDERR_LOG.write_text(cp.stderr or "", encoding="utf-8")


def _print_claude_tail(cp: subprocess.CompletedProcess) -> None:
    """Print a bounded, safe tail of Claude's output plus the full-log paths."""
    print(f"---- claude stdout (last {LOG_TAIL_LINES} lines) ----")
    print(_tail(cp.stdout))
    print(f"---- claude stderr (last {LOG_TAIL_LINES} lines) ----")
    print(_tail(cp.stderr))
    print(f"Full Claude logs: {CLAUDE_STDOUT_LOG} , {CLAUDE_STDERR_LOG}")


def build_claude_cmd(flag: str, prompt: str, permission_mode: str) -> list[str]:
    """The non-interactive Claude invocation: flags first, prompt last."""
    return [CLAUDE_BIN, flag, PERMISSION_MODE_FLAG, permission_mode, prompt]


def run_claude(
    flag: str, prompt: str, permission_mode: str, *, env: Optional[dict] = None
) -> subprocess.CompletedProcess:
    """Run Claude non-interactively, persist its logs, fail closed on a bad rc."""
    cp = _run(build_claude_cmd(flag, prompt, permission_mode), env=env)
    _write_claude_logs(cp)
    if cp.returncode != 0:
        _print_claude_tail(cp)
        fail_closed(
            f"Claude Code non-interactive run failed (rc={cp.returncode}); "
            f"see {CLAUDE_STDOUT_LOG} , {CLAUDE_STDERR_LOG}"
        )
    return cp


def discover_verifiers() -> list[Path]:
    return sorted(REPO_ROOT.glob("verify_*.py"))


def run_all_verifiers() -> None:
    for path in discover_verifiers():
        cp = _run([sys.executable, path.name])
        if cp.returncode != 0:
            fail_closed(f"verifier failed: {path.name} (rc={cp.returncode})")


def run_run_analysis() -> None:
    cp = _run([sys.executable, RUN_ANALYSIS])
    if cp.returncode != 0:
        fail_closed(f"run_analysis.py failed (rc={cp.returncode})")


def run_relay_pipeline(*, real_review: bool) -> None:
    cmd = [sys.executable, str(PIPELINE)]
    if real_review:
        cmd.append("--yes-real")          # explicit billed override; preserves guard
    cp = _run(cmd)
    if cp.returncode != 0:
        fail_closed(f"relay pipeline failed (rc={cp.returncode})")


def run_show_next() -> str:
    cp = _run([sys.executable, str(OPERATOR), *ALLOWED_OPERATOR_ARGS])
    if cp.returncode != 0:
        fail_closed("relay_operator show-next failed (next prompt missing?)")
    return cp.stdout or ""


# --------------------------------------------------------------------------- #
# changed-file policy enforcement (Allowed files: / Forbidden: from the prompt)
# --------------------------------------------------------------------------- #
# Without an explicit "Allowed files:" section the runner only tolerates relay
# runtime artifacts under this prefix; any other repo change fails closed.
RUNTIME_ARTIFACT_PREFIX = "ai_relay/tasks/"


def _norm_path(p: str) -> str:
    return p.replace("\\", "/").strip().strip('"').strip("`").strip()


def _extract_path_token(item: str) -> str:
    """Pull a single repo path out of a list-item line (ignoring trailing prose)."""
    token = item.strip().lstrip("-*+").strip().strip("`").strip()
    if not token:
        return ""
    token = token.split()[0]            # the path comes first; prose may follow
    return _norm_path(token).rstrip(",;")


def _parse_file_section(text: str, header_prefix: str) -> list[str]:
    """Parse a '<header>:' section of bullet paths (e.g. 'Allowed files:').

    Supports a bullet list following the header and/or inline values on the
    header line itself. Returns [] when the section is absent.
    """
    items: list[str] = []
    in_section = False
    started = False
    for raw in text.splitlines():
        stripped = raw.strip()
        demarked = stripped.lstrip("#*_> ").strip()
        low = demarked.lower()
        if not in_section:
            if low.startswith(header_prefix) and ":" in demarked:
                in_section = True
                after = demarked.split(":", 1)[1].strip().strip("*_").strip()
                if after:               # inline: "Allowed files: a.md, b.md"
                    for piece in re.split(r"[,\s]+", after):
                        tok = _norm_path(piece).rstrip(",;")
                        if tok:
                            items.append(tok)
                            started = True
            continue
        if re.match(r"^[\s>]*[-*+]\s+", raw):
            tok = _extract_path_token(stripped)
            if tok:
                items.append(tok)
                started = True
            continue
        if not stripped:
            if started:
                break                   # a blank line ends a started list
            continue                    # tolerate a blank between header and list
        break                           # any non-bullet line ends the section
    return items


def _path_matches(changed: str, pattern: str) -> bool:
    changed = _norm_path(changed)
    pattern = _norm_path(pattern).rstrip("/")
    if not changed or not pattern:
        return False
    if changed == pattern:
        return True
    if changed.startswith(pattern + "/"):           # pattern names a directory
        return True
    if any(ch in pattern for ch in "*?["):          # glob pattern
        return fnmatch.fnmatch(changed, pattern) or fnmatch.fnmatch(changed, pattern + "/*")
    return False


def _is_runtime_task_artifact(path: str) -> bool:
    return _norm_path(path).startswith(RUNTIME_ARTIFACT_PREFIX)


def _name_only(cmd: list[str]) -> set[str]:
    cp = _run(cmd)
    if cp.returncode != 0:
        return set()
    return {_norm_path(line) for line in (cp.stdout or "").splitlines() if line.strip()}


def changed_files(before_head: str, after_head: str) -> set[str]:
    """Every repo path Claude touched: working tree + staged + any new commit(s).

    ``--untracked-files=all`` is required: a bare ``git status --porcelain``
    collapses a newly created *untracked directory* into a single ``?? dir/``
    entry and never lists the files inside it. That would let the changed-file
    policy see only the directory — silently hiding (and so failing to deny via
    ``Forbidden:``) every file Claude wrote inside it, and over-granting any
    ``Allowed files:`` directory entry. ``-uall`` makes git enumerate each
    untracked file individually so the policy evaluates real file paths.
    """
    files: set[str] = set()
    cp = _run(["git", "status", "--porcelain", "--untracked-files=all"])
    if cp.returncode != 0:
        fail_closed("`git status` failed while collecting changed files")
    for raw in (cp.stdout or "").splitlines():
        if not raw.strip():
            continue
        path_part = raw[3:] if len(raw) >= 4 else raw.strip()
        if " -> " in path_part:                     # rename / copy: old -> new
            old, new = path_part.split(" -> ", 1)
            files.add(_norm_path(old))
            files.add(_norm_path(new))
        else:
            files.add(_norm_path(path_part))
    files |= _name_only(["git", "diff", "--name-only"])
    files |= _name_only(["git", "diff", "--name-only", "--cached"])
    if before_head and after_head and before_head != after_head:
        files |= _name_only(["git", "diff", "--name-only", before_head, after_head])
    return {f for f in files if f}


def enforce_changed_file_policy(prompt_text: str, changed: set[str]) -> None:
    """Fail closed unless every changed file is permitted by the prompt's policy.

    Reads an optional 'Allowed files:' and 'Forbidden:' section from the prompt.
    Forbidden always wins. With an Allowed list, every changed file must match it.
    Without an Allowed list, only relay runtime artifacts under ai_relay/tasks/ are
    tolerated; anything else fails closed and requires an explicit Allowed files
    list. Files are never auto-restored — the operator decides how to recover.
    """
    allowed = _parse_file_section(prompt_text, "allowed files")
    forbidden = _parse_file_section(prompt_text, "forbidden")
    ordered = sorted(changed)

    print("[policy] files changed by Claude:")
    for f in ordered:
        print(f"  - {f}")

    # Defence in depth: changed_files() enumerates untracked files individually
    # (git -uall), so a collapsed untracked-directory entry ('dir/') should never
    # reach here. If one ever does (older git, an unexpected porcelain form), the
    # policy cannot reason about it at file granularity — a directory entry could
    # hide forbidden files and would wrongly satisfy an Allowed directory entry —
    # so fail closed rather than evaluate a directory as if it were a single file.
    dir_entries = [f for f in ordered if f.endswith("/")]
    if dir_entries:
        fail_closed(
            "changed set contains un-enumerated directory entries (cannot apply the "
            "file-level policy to a whole directory): " + ", ".join(dir_entries)
        )

    # Forbidden takes precedence whether or not an Allowed list is present.
    if forbidden:
        print(f"[policy] Forbidden entries: {', '.join(forbidden)}")
        hits = [f for f in ordered if any(_path_matches(f, p) for p in forbidden)]
        if hits:
            fail_closed("changed files match the prompt 'Forbidden' policy: "
                        + ", ".join(hits))

    if allowed:
        print(f"[policy] Allowed entries: {', '.join(allowed)}")
        violations = [f for f in ordered if not any(_path_matches(f, p) for p in allowed)]
        if violations:
            fail_closed(
                "changed files are NOT in the prompt 'Allowed files' policy: "
                + ", ".join(violations)
                + "  (allowed: " + ", ".join(allowed) + ")"
            )
        print("[policy] all changed files are within the Allowed files list.")
        return

    # No Allowed files section: conservative default — runtime artifacts only.
    violations = [f for f in ordered if not _is_runtime_task_artifact(f)]
    if violations:
        fail_closed(
            "claude_next_prompt.md has no 'Allowed files:' section, so repo changes "
            "are refused (conservative default; only " + RUNTIME_ARTIFACT_PREFIX
            + " runtime artifacts are allowed without an explicit list). Require an "
            "explicit Allowed files list. Unexpected changed files: "
            + ", ".join(violations)
        )
    print("[policy] no Allowed files section; only runtime task artifacts changed — OK.")


# --------------------------------------------------------------------------- #
# verdict classification (fail-closed)
# --------------------------------------------------------------------------- #
GREEN, YELLOW, RED = "GREEN", "YELLOW", "RED"

_RED_MARKERS = (
    "hard stop", "do not continue automatically",
    "recommended action: escalate", "relay verdict: red", "relay verdict: unknown",
)
_YELLOW_MARKERS = (
    "stop and ask", "recommended action: hold", "relay verdict: yellow",
)


def classify_next(text: str) -> str:
    low = text.lower()
    if any(m in low for m in _RED_MARKERS):
        return RED
    if any(m in low for m in _YELLOW_MARKERS):
        return YELLOW
    if "relay verdict: green" in low and "proceed" in low:
        return GREEN
    return RED  # anything unrecognised is a fail-closed hard stop


# --------------------------------------------------------------------------- #
# iteration bound
# --------------------------------------------------------------------------- #
def effective_iterations(requested: int) -> int:
    if requested < 1:
        fail_closed("--max-iterations must be >= 1")
    if requested > MAX_ITER_CAP:
        print(f"--max-iterations {requested} exceeds hard cap {MAX_ITER_CAP}; "
              f"clamping to {MAX_ITER_CAP}.")
        return MAX_ITER_CAP
    return requested


# --------------------------------------------------------------------------- #
# the bounded autonomous loop
# --------------------------------------------------------------------------- #
def run_autonomous(
    *,
    real_review: bool = False,
    max_iterations: int = DEFAULT_ITERATIONS,
    permission_mode: str = DEFAULT_PERMISSION_MODE,
    allow_api_env: bool = False,
) -> int:
    total = effective_iterations(max_iterations)
    claude_env = build_claude_env(allow_api_env=allow_api_env)
    flag = detect_claude_noninteractive(env=claude_env)

    print("=" * 72)
    print(f" AI RELAY AUTONOMOUS RUNNER — review mode: "
          f"{'REAL (billed)' if real_review else 'DRY-RUN'}  (max {total} iteration(s))")
    print(f" Claude permission mode: {permission_mode}")
    print(f" Claude API-auth env: {'kept (opt-in)' if allow_api_env else 'stripped (subscription auth)'}")
    print("=" * 72)

    for i in range(1, total + 1):
        print(f"\n--- iteration {i}/{total} ---")

        # pre-checks
        ensure_no_stop_lock()
        ensure_clean_git()

        # feed the current next prompt to Claude Code non-interactively
        prompt = read_next_prompt()
        before_head = git_head()
        print(f"[iter {i}] feeding next prompt to Claude Code ({flag}, {permission_mode})...")
        cp = run_claude(flag, prompt, permission_mode, env=claude_env)

        # A clean exit is NOT enough: Claude must actually have changed the repo
        # (working-tree changes) or made a local commit. Otherwise this is a
        # false success and we must not let the relay pipeline report GREEN.
        after_status = git_status_short()
        after_head = git_head()
        made_changes = bool(after_status) or (after_head != before_head)
        if not made_changes:
            _print_claude_tail(cp)
            fail_closed(
                "Claude run completed but made no changes (no working-tree changes "
                f"and no new local commit); full logs: {CLAUDE_STDOUT_LOG} , "
                f"{CLAUDE_STDERR_LOG}"
            )

        # Enforce the prompt's changed-file policy BEFORE running any verifier,
        # analysis, or the relay pipeline — an out-of-policy change must never be
        # allowed to reach a GREEN/PROCEED verdict.
        print(f"[iter {i}] Claude made repo changes — enforcing changed-file policy...")
        enforce_changed_file_policy(prompt, changed_files(before_head, after_head))

        # re-evaluate the repo with the existing tooling (only after a policy-clean change)
        print(f"[iter {i}] within policy — running verifiers, analysis, relay pipeline, show-next...")
        run_all_verifiers()
        run_run_analysis()
        run_relay_pipeline(real_review=real_review)
        run_show_next()

        # a guard may have tripped during the pipeline
        if STOP_LOCK.exists():
            print(f"[iter {i}] STOP.lock present after pipeline — HARD STOP.")
            return 2

        verdict = classify_next(read_next_prompt())
        if verdict == RED:
            print(f"[iter {i}] verdict RED/ESCALATE — HARD STOP; do not continue.")
            return 2
        if verdict == YELLOW:
            print(f"[iter {i}] verdict YELLOW/HOLD — STOP and ASK the operator before continuing.")
            return 2

        print(f"[iter {i}] verdict GREEN/PROCEED.")

    print(f"\nAutonomous run finished: {total} iteration(s), all GREEN/PROCEED. "
          "No push performed.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bounded autonomous Claude-Code <-> OpenAI-review runner. Feeds the "
        "relay next prompt to Claude Code non-interactively and loops (hard-capped). "
        "DRY-RUN review by default; --real-review for an explicit billed review."
    )
    parser.add_argument(
        "--real-review", action="store_true",
        help="run the relay review for real (billed OpenAI; maps to the pipeline's "
        "--yes-real explicit confirmation). Default is a free DRY-RUN review.",
    )
    parser.add_argument(
        "--max-iterations", type=int, default=DEFAULT_ITERATIONS,
        help=f"iterations to run (default {DEFAULT_ITERATIONS}, hard cap {MAX_ITER_CAP})",
    )
    parser.add_argument(
        "--claude-cmd", default=None, metavar="PATH-OR-COMMAND",
        help="Claude Code CLI command or path to launch (no shell). Overrides the "
        f"{CLAUDE_CMD_ENV} env var. If omitted, on Windows the first existing of "
        "claude.cmd/claude.exe/claude.bat/claude is used (never a .ps1 shim); "
        f"otherwise '{DEFAULT_CLAUDE_CMD}'. A configured-but-missing command fails closed.",
    )
    parser.add_argument(
        "--claude-permission-mode", default=DEFAULT_PERMISSION_MODE, metavar="MODE",
        help=f"Claude permission mode (default {DEFAULT_PERMISSION_MODE}). Allowed: "
        f"{', '.join(ALLOWED_PERMISSION_MODES)}. acceptEdits lets Claude edit the repo "
        "non-interactively; plan makes no edits (a no-op then fails closed). Any other "
        "value is rejected fail-closed; no permission-skipping mode is ever accepted.",
    )
    parser.add_argument(
        "--allow-claude-api-env", action="store_true",
        help="keep the Anthropic API-auth env vars ("
        + ", ".join(CLAUDE_API_AUTH_ENV_VARS) + ") in the Claude subprocess. By "
        "default they are stripped so Claude Code uses your Claude subscription/"
        "session auth instead of API-credit billing ('Credit balance is too low').",
    )
    args = parser.parse_args(argv)

    permission_mode = args.claude_permission_mode
    if permission_mode not in ALLOWED_PERMISSION_MODES:
        fail_closed(
            f"unsupported --claude-permission-mode {permission_mode!r}; "
            f"allowed: {', '.join(ALLOWED_PERMISSION_MODES)}"
        )

    global CLAUDE_BIN
    CLAUDE_BIN = select_claude_command(args.claude_cmd)
    print(f"Claude Code command: {CLAUDE_BIN}")

    return run_autonomous(
        real_review=args.real_review,
        max_iterations=args.max_iterations,
        permission_mode=permission_mode,
        allow_api_env=args.allow_claude_api_env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
