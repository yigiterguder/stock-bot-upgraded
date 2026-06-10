"""
Escalation-policy classifier for the AI relay subsystem.

A deterministic, local-only classifier that labels proposed file changes and
suspicious diff markers as GREEN / YELLOW / RED *before* any future model
handoff or auto-commit logic decides what to do with them. It is pure: it reads
no files, runs no commands, contacts no network, and reads no API keys. Given a
list of change subjects (paths) and optional diff markers it returns a verdict
plus a human-readable reason for every finding.

Severity ladder (the overall verdict is the worst single finding):

  GREEN  — safe to proceed without escalation:
             * verifier scripts (verify_*.py)
             * tests and synthetic fixtures (tests/, test_*.py, *_test.py)
             * docs / status files (*.md, README, PROJECT_STATUS.md)
             * ai_relay local tooling source (ai_relay/*.py)
             * audit-only files (audit/, *audit*.py)

  YELLOW — production change; needs a human / model review before handoff:
             * production source edits / runtime behaviour code
             * broker / state / reconciliation implementation files
             * large-refactor indicators
             * unknown source paths (fail-closed: never silently GREEN)

  RED    — must NOT be auto-handled; hard-stop:
             * runtime config changes
             * risk / sizing changes
             * live / account-mode changes
             * order submit / cancel / replace path changes
             * readiness-gate bypass / failed-gate override
             * secrets / API-key handling changes
             * state / report / cache / journal / runtime artifacts
             * push-related actions
             * any unknown *risky* path or suspicious diff marker (fail-closed)

Design rules (mirror the discipline of review_packet.py / verifier_summary.py):
  * No network, no API keys, no OpenAI / Anthropic calls.
  * Fully deterministic and side-effect free: the only way a subject becomes
    GREEN is by explicitly matching a safe rule. Anything unmatched falls
    closed to YELLOW, and anything unmatched that carries a risky token falls
    closed to RED. Suspicious markers fall closed to RED.
  * Changes no trading / config / risk / live / order / readiness / broker
    behaviour; it merely *labels* proposed changes.

Run:  python ai_relay/escalation_policy.py <path> [<path> ...] [--marker TEXT]
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence


# --------------------------------------------------------------------------- #
# severity ladder
# --------------------------------------------------------------------------- #
GREEN = "GREEN"
YELLOW = "YELLOW"
RED = "RED"

_RANK = {GREEN: 0, YELLOW: 1, RED: 2}


def worst(levels: Iterable[str]) -> str:
    """Return the most severe level; GREEN if the iterable is empty."""
    out = GREEN
    for lvl in levels:
        if _RANK[lvl] > _RANK[out]:
            out = lvl
    return out


@dataclass(frozen=True)
class Finding:
    subject: str
    level: str
    reason: str


@dataclass
class Classification:
    findings: list[Finding] = field(default_factory=list)

    @property
    def level(self) -> str:
        return worst(f.level for f in self.findings)

    def render(self) -> str:
        lines = [f"VERDICT: {self.level}"]
        for f in self.findings:
            lines.append(f"  [{f.level}] {f.subject} — {f.reason}")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# path helpers
# --------------------------------------------------------------------------- #
def _norm(path: str) -> str:
    """Lower-cased, forward-slash path with any leading ./ stripped."""
    p = path.strip().replace("\\", "/").lower()
    while p.startswith("./"):
        p = p[2:]
    return p


def _dirs(norm: str) -> list[str]:
    """Directory components of a normalised path (excludes the basename)."""
    parts = norm.split("/")
    return parts[:-1]


def _base(norm: str) -> str:
    return norm.rsplit("/", 1)[-1]


# Tokens that make an otherwise-unknown path "risky" -> fail closed to RED.
_RISKY_TOKENS = (
    "config", "risk", "sizing", "live", "account", "order", "submit",
    "cancel", "replace", "secret", "credential", "apikey", "api_key",
    "token", "password", "readiness", "gate", "bypass", "override",
    "push", "broker", "ledger",
)

# Directories whose source files are production code -> YELLOW.
_SOURCE_DIRS = ("data", "strategy", "execution", "orchestration", "state", "analysis")

# Root-level production source files -> YELLOW (broker/reconciliation/runtime).
_SOURCE_FILES = {
    "stock_bot_1h.py", "stock_bot_daily.py", "run_analysis.py",
    "signal_status.py", "export_closed_trades.py",
}

# Root-level files that are RED outright (config SSOT / live & readiness gates).
_RED_SOURCE_FILES = {"bot_config.py", "live_gates.py"}

_DATA_EXT = (".json", ".csv")


# --------------------------------------------------------------------------- #
# path classification (first matching rule wins; ordered most-risky first)
# --------------------------------------------------------------------------- #
def classify_path(path: str) -> Finding:
    norm = _norm(path)
    base = _base(norm)
    dirs = _dirs(norm)

    def red(reason: str) -> Finding:
        return Finding(path, RED, reason)

    def yellow(reason: str) -> Finding:
        return Finding(path, YELLOW, reason)

    def green(reason: str) -> Finding:
        return Finding(path, GREEN, reason)

    # ---- RED: secrets / API-key handling -------------------------------- #
    if base == ".env" or norm.endswith(".env") or base.endswith((".pem", ".key")):
        return red("secrets / credential file")
    if any(tok in norm for tok in ("api_key", "apikey", "secret", "credential", "password")):
        return red("secrets / API-key handling change")

    # ---- RED: push action ----------------------------------------------- #
    if base == "push" or "git push" in norm:
        return red("push-related action")

    # ---- RED: runtime artifacts (data files, never source) -------------- #
    if dirs[:1] == ["reports"]:
        return red("generated report artifact")
    if dirs[:2] == ["ai_relay", "tasks"] or dirs[:2] == ["ai_relay", "logs"]:
        return red("ai_relay runtime artifact")
    if dirs and dirs[0] == "logs":
        return red("runtime log artifact")
    if base.endswith(_DATA_EXT):
        if base.startswith(("paper_trade_state", "live_state", "latest_signal", "cache")):
            return red("runtime state/cache artifact")
        if base.endswith("_state.json") or base == "closed_trades.csv":
            return red("runtime state artifact")
        if "journal" in base or base.startswith("signals_"):
            return red("journal / signal runtime artifact")

    # ---- RED: runtime config -------------------------------------------- #
    if base in _RED_SOURCE_FILES:
        return red("config SSOT / live & readiness gate source")
    if base.endswith(".json") and "config" in base:
        return red("runtime config change")

    # ---- RED: risk / sizing --------------------------------------------- #
    if "risk" in dirs or "sizing" in base:
        return red("risk / sizing change")

    # ---- RED: live / account-mode --------------------------------------- #
    if "live" in dirs or "account_mode" in norm:
        return red("live / account-mode change")

    # ---- RED: order submit / cancel / replace path ---------------------- #
    if "execution" in dirs and any(t in base for t in ("order", "submit", "cancel", "replace")):
        return red("order submit/cancel/replace path change")

    # ---- GREEN: explicit safe categories -------------------------------- #
    if base.startswith("verify_") and base.endswith(".py") and not dirs:
        return green("verifier script")
    if "tests" in dirs or base.startswith("test_") or base.endswith("_test.py"):
        return green("test / synthetic fixture")
    if base.endswith((".md", ".rst")) or base in ("project_status.md", "readme.md"):
        return green("docs / status file")
    if dirs[:1] == ["ai_relay"] and base.endswith(".py"):
        return green("ai_relay local tooling source")
    if "audit" in dirs or ("audit" in base and base.endswith(".py")):
        return green("audit-only file")

    # ---- YELLOW: known production source -------------------------------- #
    if (dirs and dirs[0] in _SOURCE_DIRS) or base in _SOURCE_FILES:
        return yellow("production source / runtime behaviour code")

    # ---- fail-closed default -------------------------------------------- #
    tokens = set(norm.replace("/", " ").replace(".", " ").replace("_", " ").split())
    if any(tok in norm for tok in _RISKY_TOKENS) or (tokens & set(_RISKY_TOKENS)):
        return red("unknown path carrying a risky token (fail-closed)")
    return yellow("unknown source path (fail-closed)")


# --------------------------------------------------------------------------- #
# diff-marker classification (suspicious by definition -> fail closed)
# --------------------------------------------------------------------------- #
def classify_marker(marker: str) -> Finding:
    low = marker.lower()

    def red(reason: str) -> Finding:
        return Finding(marker, RED, reason)

    if any(m in marker for m in ("<<<<<<<", ">>>>>>>", "=======")):
        return red("merge-conflict marker")
    if "git push" in low or "--force" in low or "force-with-lease" in low:
        return red("push / force-push action")
    if any(t in low for t in ("submit_order", "cancel_order", "replace_order")):
        return red("order submit/cancel/replace call")
    if any(t in low for t in ("go_live", "force_live", "account_mode", '"live"', "= live")):
        return red("live / account-mode change")
    if any(t in low for t in ("bypass", "override", "skip_gate", "disable_gate", "ignore_gate")):
        return red("readiness-gate bypass / failed-gate override")
    if any(t in low for t in ("api_key", "apikey", "secret", "password", "private key", "sk-")):
        return red("secrets / API-key handling")
    if any(t in low for t in ("http://", "https://", "requests.", "urllib", "socket(", "aiohttp")):
        return red("network access")
    if any(t in low for t in ("large-refactor", "mass-rename", "bulk-move", "large refactor")):
        return Finding(marker, YELLOW, "large-refactor indicator")
    # Any other flagged marker is suspicious and unrecognised -> fail closed.
    return red("unrecognised suspicious diff marker (fail-closed)")


# --------------------------------------------------------------------------- #
# top-level API
# --------------------------------------------------------------------------- #
def classify(paths: Sequence[str], markers: Sequence[str] = ()) -> Classification:
    """Classify proposed change paths and suspicious diff markers."""
    findings: list[Finding] = [classify_path(p) for p in paths]
    findings += [classify_marker(m) for m in markers]
    return Classification(findings=findings)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify proposed changes as GREEN / YELLOW / RED (local, no network)."
    )
    parser.add_argument("paths", nargs="*", help="proposed change paths")
    parser.add_argument(
        "--marker",
        action="append",
        default=[],
        dest="markers",
        help="a suspicious diff marker to evaluate (repeatable)",
    )
    args = parser.parse_args(argv)

    result = classify(args.paths, args.markers)
    print(result.render())
    # Exit code mirrors the verdict so callers can gate on it locally.
    return _RANK[result.level]


if __name__ == "__main__":
    raise SystemExit(main())
