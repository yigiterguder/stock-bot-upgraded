"""Import-safety under a MISSING alpaca-py (Task: lazy broker SDK) — no network.

verify_testability.py proves the lazy caches stay None when alpaca-py *is*
installed. This script proves the stronger claim the requirements/README rely on:
the pure modules and the bot import cleanly even when **alpaca-py is not
installed at all**, and every broker entry point then fails *closed* with a clear
error rather than importing the SDK at module load or trading blind.

It blocks the ``alpaca`` package via a sys.meta_path finder (this runs as its own
process, so the block is isolated to this check) and asserts:

  - importing bot_config / live_gates / signal_status / stock_bot_1h succeeds
    with no alpaca-py present;
  - no TradingClient / data client / order-SDK is constructed at import
    (lazy caches remain None);
  - the lazy SDK loader (stock_bot_1h._trading_sdk) raises ModuleNotFoundError;
  - re-exposed SDK attributes (e.g. stock_bot_1h.OrderSide) raise
    ModuleNotFoundError — fail-closed, never a silent None;
  - an unknown non-SDK attribute still raises AttributeError (hook not greedy);
  - get_trading_client() fails clearly when credentials are missing
    (RuntimeError) and when the SDK is missing but credentials are present
    (ModuleNotFoundError) — never a network attempt.

Run:  python verify_import_safety_no_alpaca.py     (exit 0 = all pass)
"""
import importlib
import sys

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok), detail))


class _BlockAlpaca:
    """Meta-path finder that makes `import alpaca[...]` raise, simulating a
    clean environment where alpaca-py was never installed."""

    def find_spec(self, name, path=None, target=None):
        if name == "alpaca" or name.startswith("alpaca."):
            raise ModuleNotFoundError(
                f"No module named {name!r} (blocked by verify_import_safety_no_alpaca)"
            )
        return None


# Drop anything already imported that we want to re-import under the block, then
# install the blocker at the front of the import system.
for _m in list(sys.modules):
    if (
        _m == "alpaca"
        or _m.startswith("alpaca.")
        or _m in {"bot_config", "live_gates", "signal_status", "stock_bot_1h"}
        or _m.startswith("data.")
        or _m.startswith("execution.")
        or _m in {"data", "execution"}
    ):
        del sys.modules[_m]
sys.meta_path.insert(0, _BlockAlpaca())

# Sanity: the block is actually effective.
try:
    importlib.import_module("alpaca")
    record("0. alpaca import is blocked for this test", False, "alpaca imported anyway")
except ModuleNotFoundError:
    record("0. alpaca import is blocked for this test", True)

# 1) pure + bot modules import with NO alpaca-py present
for mod in ("bot_config", "live_gates", "signal_status", "stock_bot_1h"):
    try:
        importlib.import_module(mod)
        record(f"1. import {mod} succeeds without alpaca-py", True)
    except Exception as e:  # noqa: BLE001 - any failure is a real regression
        record(f"1. import {mod} succeeds without alpaca-py", False,
               f"{type(e).__name__}: {e}")

b = sys.modules.get("stock_bot_1h")

# 2) nothing was constructed at import time (lazy caches still None)
if b is not None:
    record("2a. no TradingClient built at import (_trading_client is None)",
           getattr(b, "_trading_client", "MISSING") is None)
    record("2b. lazy SDK cache empty at import (_ALPACA_SDK_CACHE is None)",
           getattr(b, "_ALPACA_SDK_CACHE", "MISSING") is None)
    try:
        import data.providers as dp
        record("2c. no data client built at import (data.providers._data_client None)",
               dp._data_client is None)
    except Exception as e:  # noqa: BLE001
        record("2c. no data client built at import (data.providers._data_client None)",
               False, f"{type(e).__name__}: {e}")
    try:
        from execution import orders as o
        record("2d. execution.orders SDK import stays lazy (_SDK_CACHE None)",
               o._SDK_CACHE is None)
    except Exception as e:  # noqa: BLE001
        record("2d. execution.orders SDK import stays lazy (_SDK_CACHE None)",
               False, f"{type(e).__name__}: {e}")

    # 3) the lazy SDK loader fails closed
    try:
        b._trading_sdk()
        record("3. _trading_sdk() fails closed without alpaca-py", False,
               "returned instead of raising")
    except ModuleNotFoundError:
        record("3. _trading_sdk() fails closed without alpaca-py", True)
    except Exception as e:  # noqa: BLE001
        record("3. _trading_sdk() fails closed without alpaca-py", False,
               f"wrong error {type(e).__name__}: {e}")

    # 4) re-exposed SDK attribute fails closed (never a silent None)
    try:
        _ = b.OrderSide
        record("4. b.OrderSide fails closed without alpaca-py", False,
               "resolved instead of raising")
    except ModuleNotFoundError:
        record("4. b.OrderSide fails closed without alpaca-py", True)
    except Exception as e:  # noqa: BLE001
        record("4. b.OrderSide fails closed without alpaca-py", False,
               f"wrong error {type(e).__name__}: {e}")

    # 5) the lazy hook is not greedy: unknown attribute -> AttributeError
    try:
        _ = b.ThisAttributeDoesNotExist
        record("5. unknown attribute still raises AttributeError", False,
               "resolved instead of raising")
    except AttributeError:
        record("5. unknown attribute still raises AttributeError", True)
    except Exception as e:  # noqa: BLE001
        record("5. unknown attribute still raises AttributeError", False,
               f"wrong error {type(e).__name__}: {e}")

    # 6) broker function fails clearly when CREDENTIALS are missing
    b.ALPACA_API_KEY = ""
    b.ALPACA_API_SECRET = ""
    b._trading_client = None
    try:
        b.get_trading_client()
        record("6. get_trading_client() fails clearly when creds missing", False,
               "returned a client")
    except RuntimeError:
        record("6. get_trading_client() fails clearly when creds missing", True)
    except Exception as e:  # noqa: BLE001
        record("6. get_trading_client() fails clearly when creds missing", False,
               f"wrong error {type(e).__name__}: {e}")

    # 7) broker function fails clearly when SDK missing but creds present
    #    (creds set so we pass the cred check and reach the lazy SDK import;
    #    alpaca is still blocked, so no network/client construction occurs).
    b.ALPACA_API_KEY = "fake-key-for-test"
    b.ALPACA_API_SECRET = "fake-secret-for-test"
    b._trading_client = None
    try:
        b.get_trading_client()
        record("7. get_trading_client() fails clearly when SDK missing", False,
               "constructed a client without alpaca-py")
    except ModuleNotFoundError:
        record("7. get_trading_client() fails clearly when SDK missing", True)
    except Exception as e:  # noqa: BLE001
        record("7. get_trading_client() fails clearly when SDK missing", False,
               f"wrong error {type(e).__name__}: {e}")

print("\n=== import-safety without alpaca-py ===")
all_ok = True
for name, ok, detail in results:
    all_ok = all_ok and ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"   ({detail})" if detail else ""))
print("\nRESULT:", "ALL PASS" if all_ok else "FAILURES PRESENT")
sys.exit(0 if all_ok else 1)
