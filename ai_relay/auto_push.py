from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

DEFAULT_REMOTE = "origin"

BASE = Path(__file__).resolve().parent
REPO = BASE.parent

EXACT_PROTECTED = {
    "stock_bot_1h.py",
    "strategy_config.json",
}

SECRET_MARKERS = (
    ".env",
    "secret",
    "secrets",
    "credential",
    "credentials",
    "api_key",
    "apikey",
    "token",
)

SENSITIVE_MARKERS = (
    "broker",
    "order",
    "orders",
    "submit",
    "cancel",
    "replace",
    "risk",
    "sizing",
    "live",
    "account",
    "readiness",
    "config",
)


def _run_git(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=REPO,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def _fail(reason: str) -> int:
    print(f"AUTO-PUSH REFUSED: {reason}")
    return 2


def _norm(path: str) -> str:
    return path.replace("\\", "/").strip()


def _current_branch() -> Optional[str]:
    r = _run_git(["branch", "--show-current"])
    if r.returncode != 0:
        print(r.stdout)
        return None
    branch = r.stdout.strip()
    return branch or None


def _is_sensitive_path(path: str) -> bool:
    p = _norm(path)
    lower = p.lower()
    name = Path(lower).name

    if lower in EXACT_PROTECTED or name in EXACT_PROTECTED:
        return True

    if any(marker in lower for marker in SECRET_MARKERS):
        return True

    if name.startswith("verify_") and lower.endswith(".py"):
        return False

    if lower.endswith((".md", ".txt")):
        return False

    if lower.startswith("ai_relay/") and lower.endswith(".py"):
        return False

    if lower.endswith((".py", ".json", ".toml", ".yaml", ".yml", ".ini", ".cfg")):
        return any(marker in lower for marker in SENSITIVE_MARKERS)

    return False


def push_green(
    *,
    remote: str = DEFAULT_REMOTE,
    branch: Optional[str] = None,
    allow_sensitive: bool = False,
) -> int:
    status = _run_git(["status", "--porcelain"])
    if status.returncode != 0:
        print(status.stdout)
        return _fail("git status failed")

    if status.stdout.strip():
        print(status.stdout)
        return _fail("working tree is dirty; push requires committed-work-only")

    branch = branch or _current_branch()
    if not branch:
        return _fail("detached HEAD or unknown branch")

    fetch = _run_git(["fetch", remote, branch])
    if fetch.returncode != 0:
        print(fetch.stdout)
        return _fail(f"cannot fetch {remote}/{branch}")

    remote_ref = f"refs/remotes/{remote}/{branch}"
    verify = _run_git(["rev-parse", "--verify", remote_ref])
    if verify.returncode != 0:
        print(verify.stdout)
        return _fail(f"remote branch {remote}/{branch} does not exist")

    counts = _run_git(["rev-list", "--left-right", "--count", f"{remote_ref}...HEAD"])
    if counts.returncode != 0:
        print(counts.stdout)
        return _fail("cannot compare local branch with remote")

    parts = counts.stdout.strip().split()
    if len(parts) != 2:
        print(counts.stdout)
        return _fail("unexpected rev-list output")

    remote_ahead = int(parts[0])
    local_ahead = int(parts[1])

    if remote_ahead:
        return _fail(f"remote is ahead by {remote_ahead} commit(s); refusing non-fast-forward push")

    if local_ahead == 0:
        print("AUTO-PUSH: nothing to push.")
        return 0

    changed = _run_git(["diff", "--name-only", f"{remote_ref}..HEAD"])
    if changed.returncode != 0:
        print(changed.stdout)
        return _fail("cannot inspect unpushed commit files")

    files = [_norm(x) for x in changed.stdout.splitlines() if x.strip()]

    if not allow_sensitive:
        sensitive = [p for p in files if _is_sensitive_path(p)]
        if sensitive:
            print("AUTO-PUSH: sensitive/non-GREEN paths in unpushed commits:")
            for p in sensitive:
                print(f"  - {p}")
            return _fail("refusing GREEN-only push")

    push = _run_git(["push", remote, f"HEAD:{branch}"])
    if push.stdout:
        print(push.stdout, end="" if push.stdout.endswith("\n") else "\n")

    if push.returncode != 0:
        return _fail("git push failed")

    print(f"AUTO-PUSH: pushed {local_ahead} commit(s) to {remote}/{branch}.")
    return 0
