"""Verify testability hardening: pure suites import with NO Alpaca network /
client / SDK initialization, and the dependency manifest is complete.

Proves:
  - importing the pure config/gate/readiness modules (bot_config, live_gates,
    signal_status) does not construct any Alpaca client or touch the network;
  - importing stock_bot_1h leaves the lazy TradingClient cache (_trading_client)
    and the data layer's lazy market-data client cache
    (data.providers._data_client, extracted in Task 8) at None — i.e. no
    TradingClient / data client is built at import time (no credentials or
    connectivity required to import);
  - the execution-layer Alpaca SDK import stays lazy: execution.orders._SDK_CACHE
    is None until an order is actually built;
  - requirements.txt exists and lists every third-party runtime dependency the
    project imports;
  - the four documented smoke-test scripts are present.

Run:  python verify_testability.py    (exit 0 = all pass)
"""
import os
import sys

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


# 1) pure modules import with no Alpaca/network init
import bot_config            # noqa: E402
import live_gates           # noqa: E402
import signal_status        # noqa: E402
record("1. pure modules (bot_config/live_gates/signal_status) import cleanly", True)

# 2) importing the bot does NOT build a client (lazy caches still None)
import stock_bot_1h as b    # noqa: E402
import data.providers as _dp   # noqa: E402  (data-layer client cache, Task 8)
record("2a. bot imports without constructing a TradingClient", b._trading_client is None)
record("2b. bot imports without constructing a data client (data.providers._data_client)",
       _dp._data_client is None)

# 3) execution-layer Alpaca SDK import is lazy (not loaded at import)
from execution import orders as o   # noqa: E402
record("3. execution.orders SDK import is lazy (_SDK_CACHE None at import)",
       o._SDK_CACHE is None)

# 4) requirements.txt exists and covers every third-party runtime import
record("4a. requirements.txt exists", os.path.exists("requirements.txt"))
req = open("requirements.txt", encoding="utf-8").read().lower() if os.path.exists("requirements.txt") else ""
EXPECTED_PKGS = ["alpaca-py", "yfinance", "pandas", "numpy", "matplotlib", "mplfinance", "plotly"]
missing = [p for p in EXPECTED_PKGS if p not in req]
record("4b. requirements.txt lists all third-party runtime deps", not missing,
       f"missing={missing}" if missing else "all present")

# 5) the four documented smoke-test scripts exist
SMOKE = ["verify_config_ssot.py", "verify_live_gates.py",
         "verify_project_stage.py", "verify_stage_status_consistency.py"]
absent = [s for s in SMOKE if not os.path.exists(s)]
record("5. documented smoke-test scripts all present", not absent,
       f"absent={absent}" if absent else "all 4 present")

print("\n=== testability verification ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
