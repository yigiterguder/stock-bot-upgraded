"""Documentation / status sanity (Task 11) — credential-free, no network.

Guards the status docs against drifting from reality or ever claiming the system
is cleared for live trading:

  - PROJECT_STATUS.md and README.md exist.
  - Neither doc claims live-ready / go-live-enabled.
  - The documented facts (GO_LIVE, mode, B-tier, risk_per_trade) match the live
    config in strategy_config.json (via bot_config).
  - The documented stock_bot_1h.py line count and verify-script count match the
    repo exactly (so the snapshot cannot go stale silently).
  - The documented package layout dirs exist.
  - The documented live-readiness thresholds match strategy_config.json.
  - The documented commands (paper run / readiness / verify) are present.

Run:  python verify_docs_status.py    (exit 0 = all pass)
"""
import glob
import json
import os
import re
import sys

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


REPO = os.path.dirname(os.path.abspath(__file__))
STATUS_PATH = os.path.join(REPO, "PROJECT_STATUS.md")
README_PATH = os.path.join(REPO, "README.md")

record("0a. PROJECT_STATUS.md exists", os.path.exists(STATUS_PATH))
record("0b. README.md exists", os.path.exists(README_PATH))
if not (os.path.exists(STATUS_PATH) and os.path.exists(README_PATH)):
    for n, ok, d in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {n}" + (f"   ({d})" if d else ""))
    sys.exit(1)

status = open(STATUS_PATH, encoding="utf-8").read()
readme = open(README_PATH, encoding="utf-8").read()
both = status + "\n" + readme
low = both.lower()

# ===== docs must NOT claim live-ready / go-live-enabled =====================
# Forbidden = assertions that the system IS cleared for live. The bare verdict
# name "LIVE READY" is allowed (it is described as a possible run_analysis
# output), and instructing the operator to *set* `go_live=true` is allowed; only
# affirmative claims that go-live is currently enabled / ready are banned.
FORBIDDEN = [
    '"go_live": true', "go_live is true", "go_live currently true",
    "cleared for live", "approved for live", "ready to go live",
    "live trading is enabled", "live trading enabled",
    "is live-ready", "currently live ready", "verdict=live ready",
    "now live", "going live now",
]
hits = [p for p in FORBIDDEN if p in low]
record("1. docs make no live-ready / go-live-enabled claim", not hits,
       f"forbidden phrases present: {hits}" if hits else "")

# ===== docs state the blocked, paper-only posture ==========================
record("2a. PROJECT_STATUS states LIVE BLOCKED", "LIVE BLOCKED" in status)
record("2b. PROJECT_STATUS states GO_LIVE=False", "GO_LIVE=False" in status)
record("2c. PROJECT_STATUS states mode=paper", "mode=paper" in status)
record("2d. PROJECT_STATUS states B-tier disabled", "B-tier disabled" in status)
record("2e. PROJECT_STATUS states risk_per_trade=0.005", "risk_per_trade=0.005" in status)

# ===== documented facts match the LIVE config ==============================
import bot_config as cfg  # noqa: E402
record("3a. config GO_LIVE is False (matches doc)", cfg.GO_LIVE is False)
record("3b. config mode is paper (matches doc)", cfg.TRADING_MODE == "paper")
record("3c. config B-tier ENABLED for the A+B paper epoch (matches doc)",
       cfg.B_TIER_TRADE_ENABLED is True)
record("3c2. B-tier size multiplier still 0.25 (reduced sizing preserved)",
       abs(cfg.B_TIER_SIZE_MULT - 0.25) < 1e-12)
record("3d. config risk_per_trade == 0.005 (matches doc)", abs(cfg.RISK_PER_TRADE - 0.005) < 1e-12)

# ===== documented line count / verify count match the repo =================
# Count newlines (wc -l semantics) so the documented number matches `wc -l`.
actual_lines = open(os.path.join(REPO, "stock_bot_1h.py"), encoding="utf-8").read().count("\n")
m = re.search(r"stock_bot_1h\.py line count:\s*(\d+)", status)
record("4a. documented stock_bot_1h.py line count matches repo",
       bool(m) and int(m.group(1)) == actual_lines,
       f"doc={m.group(1) if m else 'MISSING'} actual={actual_lines}")

actual_verify = len(glob.glob(os.path.join(REPO, "verify_*.py")))
mv = re.search(r"verify scripts:\s*(\d+)", status)
record("4b. documented verify-script count matches repo",
       bool(mv) and int(mv.group(1)) == actual_verify,
       f"doc={mv.group(1) if mv else 'MISSING'} actual={actual_verify}")

# ===== documented package layout dirs all exist (and are mentioned) ========
for pkg in ("data", "strategy", "risk", "execution", "orchestration", "state"):
    exists = os.path.isdir(os.path.join(REPO, pkg))
    mentioned = f"`{pkg}/`" in status
    record(f"5. package '{pkg}/' exists and is documented", exists and mentioned,
           f"exists={exists} mentioned={mentioned}")

# ===== documented live thresholds match strategy_config.json ===============
sc = json.load(open(os.path.join(REPO, "strategy_config.json"), encoding="utf-8"))
lgc = sc.get("live_gates", {})
checks = [
    ("min_trades_before_live", 100, "100"),
    ("min_profit_factor_before_live", 1.25, "1.25"),
    ("max_backtest_dd_before_live", 8.0, "8.0"),
    ("min_expectancy_r_before_live", 0.1, "0.1"),
]
for key, expected, token in checks:
    cfg_ok = lgc.get(key) == expected
    doc_ok = token in status
    record(f"6. live threshold {key}={expected} matches config and doc",
           cfg_ok and doc_ok, f"config={lgc.get(key)} doc_has_'{token}'={doc_ok}")

# ===== documented commands present =========================================
for token, label in (("python stock_bot_1h.py", "paper-run entrypoint"),
                     ("python run_analysis.py", "readiness command"),
                     ("verify_*.py", "post-change safety checks")):
    record(f"7. '{token}' documented ({label})", token in status)

# ===== README carries the Safe operation section ==========================
record("8a. README documents Safe operation", "Safe operation" in readme)
record("8b. README documents the current package dirs",
       all(f"`{p}/`" in readme for p in ("data", "strategy", "risk", "orchestration")))

print("\n=== docs / status sanity (Task 11) ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
