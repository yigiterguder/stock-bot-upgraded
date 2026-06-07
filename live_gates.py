"""Pure, broker-free live-trading gates and mode policy.

Every function here is a pure function of (stats dict, config dict) so it can
be unit-tested without Alpaca, the network, or any global runtime state. The
bot imports these and treats them as the single decision authority for:

  - which TradingMode is active and what it permits (paper / shadow_live /
    micro_live / live),
  - whether overall readiness clears the strict pre-live bar,
  - whether a given symbol is tradable (allowlist + per-symbol readiness),
  - whether a given setup rank is tradable (enabled + per-rank readiness).

Design rule: **FAIL CLOSED**. Missing, malformed, or insufficient data must
never return "allowed". Each check returns a structured GateResult so the
report can show: which gate, current value, required value, suggested action.

Nothing in this module places orders, reads files, or touches the clock unless
a value is passed in. It is intentionally import-safe and side-effect free.
"""
from __future__ import annotations

from typing import Optional

# ---------------------------------------------------------------------------
# Trading modes
# ---------------------------------------------------------------------------
# Ordered from safest to most permissive.
MODE_PAPER = "paper"
MODE_SHADOW_LIVE = "shadow_live"
MODE_MICRO_LIVE = "micro_live"
MODE_LIVE = "live"
MODES = (MODE_PAPER, MODE_SHADOW_LIVE, MODE_MICRO_LIVE, MODE_LIVE)

# Modes in which a real-money order may EVER reach the broker. paper and
# shadow_live are signal-only by construction.
_REAL_ORDER_MODES = frozenset({MODE_MICRO_LIVE, MODE_LIVE})


def parse_mode(value) -> tuple[str, list[str]]:
    """Normalize a configured mode string. Unknown/empty -> safest mode.

    Returns (mode, warnings). An unrecognized mode degrades to ``paper`` (no
    real orders) with a warning rather than raising, so a typo in config can
    never accidentally enable real trading.
    """
    warnings: list[str] = []
    if not isinstance(value, str):
        return MODE_PAPER, [f"mode is {type(value).__name__}, expected str; defaulting to paper"]
    norm = value.strip().lower()
    if norm not in MODES:
        return MODE_PAPER, [f"unknown mode {value!r}; defaulting to paper (no real orders)"]
    return norm, warnings


def mode_allows_real_orders(mode: str) -> bool:
    """True only for micro_live / live. Fail-closed for anything else."""
    return mode in _REAL_ORDER_MODES


def _get(cfg, *path, default=None):
    """Safe nested lookup into a config dict; returns default on any miss."""
    cur = cfg
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur if cur is not None else default


def mode_policy(mode: str, cfg: dict) -> dict:
    """Resolve what a mode permits, from config. Pure.

    Keys:
      real_orders            -- may a real order reach the broker at all
      max_open_positions     -- concurrent open-position cap (None = strategy default)
      b_tier_allowed         -- may B-tier ever be submitted in this mode
      risk_per_trade_cap     -- hard ceiling on risk_per_trade (None = no extra cap)
      apply_live_risk_mult   -- whether LIVE_RISK_MULTIPLIER is applied
      requires_fresh_readiness -- block orders if readiness is missing/stale
      daily_kill_switch      -- daily-loss kill switch must be active
    """
    real = mode_allows_real_orders(mode)
    # B-tier is disabled everywhere unless explicitly enabled in config AND we
    # are in full `live` mode. micro_live never trades B-tier.
    b_tier_cfg = bool(_get(cfg, "execution", "b_tier_trade_enabled", default=False))
    b_tier_rank_enabled = bool(_get(cfg, "per_rank_gates", "B", "enabled", default=False))
    b_tier_allowed = (mode == MODE_LIVE) and b_tier_cfg and b_tier_rank_enabled

    if mode == MODE_MICRO_LIVE:
        return {
            "mode": mode,
            "real_orders": real,
            "max_open_positions": int(_get(cfg, "micro_live", "max_open_positions", default=1)),
            "b_tier_allowed": False,
            "risk_per_trade_cap": _get(cfg, "micro_live", "max_risk_per_trade", default=0.001),
            "apply_live_risk_mult": True,
            "requires_fresh_readiness": True,
            "daily_kill_switch": True,
        }
    if mode == MODE_LIVE:
        return {
            "mode": mode,
            "real_orders": real,
            "max_open_positions": None,  # uses strategy MAX_OPEN_PLUS_PENDING
            "b_tier_allowed": b_tier_allowed,
            "risk_per_trade_cap": None,
            "apply_live_risk_mult": True,
            "requires_fresh_readiness": True,
            "daily_kill_switch": True,
        }
    # paper / shadow_live: signal-only, no real orders, no extra risk caps.
    return {
        "mode": mode,
        "real_orders": False,
        "max_open_positions": None,
        "b_tier_allowed": False,
        "risk_per_trade_cap": None,
        "apply_live_risk_mult": False,
        "requires_fresh_readiness": False,
        "daily_kill_switch": True,
    }


# ---------------------------------------------------------------------------
# Structured gate results
# ---------------------------------------------------------------------------
def gate(name: str, ok: bool, current, required, action: str) -> dict:
    """Build one structured gate result for honest reporting."""
    return {
        "gate": name,
        "ok": bool(ok),
        "current": current,
        "required": required,
        "action": action,
    }


def render_failures(results: list[dict]) -> list[str]:
    """Human-readable strings for the FAILED gates only."""
    out = []
    for r in results:
        if not r.get("ok", False):
            out.append(
                f"{r['gate']}: current={r['current']} required={r['required']} "
                f"-> {r['action']}"
            )
    return out


def all_ok(results: list[dict]) -> bool:
    return all(r.get("ok", False) for r in results)


# ---------------------------------------------------------------------------
# Symbol allowlist (config) + per-symbol readiness
# ---------------------------------------------------------------------------
def symbol_trade_status(symbol: str, cfg: dict) -> str:
    """Classify a symbol from the config allowlists: 'trade' | 'watch' |
    'disabled'. A symbol that is disabled, or not in trade_symbols, is never
    traded. disabled takes precedence, then watch, then trade. A symbol absent
    from all lists is treated as 'disabled' (fail closed)."""
    sym = (symbol or "").upper()
    disabled = {s.upper() for s in _get(cfg, "symbols", "disabled_symbols", default=[]) or []}
    watch = {s.upper() for s in _get(cfg, "symbols", "watch_symbols", default=[]) or []}
    trade = {s.upper() for s in _get(cfg, "symbols", "trade_symbols", default=[]) or []}
    if sym in disabled:
        return "disabled"
    if sym in watch:
        return "watch"
    if sym in trade:
        return "trade"
    return "disabled"


def symbol_is_tradable(symbol: str, cfg: dict) -> bool:
    """True only when the symbol is on the trade allowlist (not watch/disabled).
    Convenience wrapper over symbol_trade_status for the hot loop / tests."""
    return symbol_trade_status(symbol, cfg) == "trade"


def _clean_symbols(seq) -> set:
    """Normalize a config symbol list: drop non-strings/blanks, strip, upper,
    de-duplicate. Fail-closed: a None / non-iterable / garbage entry yields an
    empty set rather than raising."""
    out = set()
    if not isinstance(seq, (list, tuple, set)):
        return out
    for s in seq:
        if isinstance(s, str) and s.strip():
            out.add(s.strip().upper())
    return out


def resolve_universe(cfg: dict) -> dict:
    """Resolve strategy_config.json -> symbols{} into DISJOINT, fail-closed
    buckets. This is the single source of truth for the trading universe;
    the bot must derive its entry/watch/disabled sets from here rather than
    from any hardcoded list.

    Precedence mirrors symbol_trade_status: disabled > watch > trade, so a
    symbol listed in two buckets can never be upgraded into 'trade'. A symbol
    absent from every list appears in NO bucket (it is therefore never an
    entry or watch candidate -> fail closed; it can only ever be touched if it
    has live broker/pending state, via managed_universe()).

    Returns {'trade': [...], 'watch': [...], 'disabled': [...]} - each an
    uppercased, de-duplicated, sorted list.
    """
    disabled = _clean_symbols(_get(cfg, "symbols", "disabled_symbols", default=[]))
    watch = _clean_symbols(_get(cfg, "symbols", "watch_symbols", default=[])) - disabled
    trade = _clean_symbols(_get(cfg, "symbols", "trade_symbols", default=[])) - disabled - watch
    return {"trade": sorted(trade), "watch": sorted(watch), "disabled": sorted(disabled)}


def managed_universe(cfg: dict, *, broker_positions=(), broker_orders=(),
                     pending_orders=()) -> dict:
    """Split the run's symbols into the entry universe vs the full managed set.
    Pure + fail-closed; combines the config buckets with live broker/pending
    state (which the bot supplies).

      entry_symbols   -- 'trade' bucket: the ONLY symbols eligible for NEW
                         entries (still subject to per-symbol readiness / rank /
                         risk gates downstream; eligibility != permission).
      watch_symbols   -- 'watch' bucket: evaluated/logged, never new entries.
      disabled_symbols-- 'disabled' bucket (explicit), for reporting.
      managed_symbols -- entry ∪ watch ∪ any symbol that currently has a real
                         broker position/order or a local pending order. A
                         disabled or absent symbol appears here ONLY because it
                         carries broker/pending state requiring safety
                         management - never because it is tradable.
    """
    u = resolve_universe(cfg)
    entry = set(u["trade"])
    watch = set(u["watch"])
    broker_state = (_clean_symbols(broker_positions)
                    | _clean_symbols(broker_orders)
                    | _clean_symbols(pending_orders))
    managed = entry | watch | broker_state
    return {
        "entry_symbols": sorted(entry),
        "watch_symbols": sorted(watch),
        "disabled_symbols": list(u["disabled"]),
        "managed_symbols": sorted(managed),
    }


def evaluate_symbol_readiness(metrics: Optional[dict], symbol: str, cfg: dict) -> list[dict]:
    """Per-symbol readiness gates. `metrics` is one symbol's aggregate bundle
    (from live_readiness.aggregate_metrics) or None when the symbol has no
    closed trades. Fail-closed on missing data."""
    g = _get(cfg, "per_symbol_gates", default={}) or {}
    min_trades = g.get("min_trades", 30)
    min_exp = g.get("min_expectancy_r", 0.0)
    min_pf = g.get("min_profit_factor", 1.0)
    max_cl = g.get("max_consecutive_losses", 5)
    max_dd = g.get("max_drawdown_pct", 10.0)

    if not isinstance(metrics, dict):
        return [gate(f"symbol[{symbol}].data", False, "no closed trades",
                     f">= {min_trades} trades",
                     "collect paper trades for this symbol before trading it")]

    n = metrics.get("trades", 0)
    exp = metrics.get("expectancy_r")
    pf = metrics.get("profit_factor")
    cl = metrics.get("max_consecutive_losses", 0)
    dd = metrics.get("max_drawdown_pct", 0.0)
    results = [
        gate(f"symbol[{symbol}].trades", isinstance(n, (int, float)) and n >= min_trades,
             n, f">= {min_trades}", "accumulate more closed trades for this symbol"),
        gate(f"symbol[{symbol}].expectancy_r",
             isinstance(exp, (int, float)) and exp > min_exp,
             exp, f"> {min_exp}", "symbol is not profitable; keep watch-only until it recovers"),
        gate(f"symbol[{symbol}].profit_factor",
             isinstance(pf, (int, float)) and pf >= min_pf,
             pf, f">= {min_pf} (None=no losses yet)",
             "needs a positive profit factor over a real sample"),
        gate(f"symbol[{symbol}].max_consecutive_losses",
             isinstance(cl, (int, float)) and cl <= max_cl,
             cl, f"<= {max_cl}", "loss-streak too long; investigate before trading"),
        gate(f"symbol[{symbol}].max_drawdown_pct",
             isinstance(dd, (int, float)) and dd <= max_dd,
             dd, f"<= {max_dd}", "symbol drawdown exceeds limit"),
    ]
    return results


def evaluate_setup_rank_readiness(metrics: Optional[dict], rank: str, cfg: dict) -> list[dict]:
    """Per-setup-rank readiness gates. Enforces the per-rank `enabled` flag
    (B is hard-disabled by default) plus metric bars. Fail-closed."""
    rk = (rank or "").upper()
    rg = _get(cfg, "per_rank_gates", rk, default=None)
    enabled = bool(_get(cfg, "per_rank_gates", rk, "enabled", default=False))

    results = [
        gate(f"rank[{rk}].enabled", enabled, enabled, "true",
             "rank is disabled in config; not eligible for live orders"),
    ]
    if not isinstance(rg, dict):
        results.append(gate(f"rank[{rk}].config", False, "missing", "present",
                            "no per_rank_gates entry for this rank"))
        return results

    min_trades = rg.get("min_trades", 50)
    min_exp = rg.get("min_expectancy_r", 0.05)
    min_pf = rg.get("min_profit_factor", 1.1)

    if not isinstance(metrics, dict):
        results.append(gate(f"rank[{rk}].data", False, "no closed trades",
                            f">= {min_trades} trades",
                            "collect paper trades at this rank first"))
        return results

    n = metrics.get("trades", 0)
    exp = metrics.get("expectancy_r")
    pf = metrics.get("profit_factor")
    results += [
        gate(f"rank[{rk}].trades", isinstance(n, (int, float)) and n >= min_trades,
             n, f">= {min_trades}", "accumulate more closed trades at this rank"),
        gate(f"rank[{rk}].expectancy_r", isinstance(exp, (int, float)) and exp > min_exp,
             exp, f"> {min_exp}", "rank expectancy not high enough"),
        gate(f"rank[{rk}].profit_factor", isinstance(pf, (int, float)) and pf >= min_pf,
             pf, f">= {min_pf} (None=no losses yet)", "rank profit factor too low"),
    ]
    return results


# ---------------------------------------------------------------------------
# Extended overall gate (the strict checks layered on top of the bot's
# existing trades/expectancy/drawdown/R-coverage/scope/staleness gate)
# ---------------------------------------------------------------------------
def evaluate_account_state_gate(state: Optional[dict], cfg: dict) -> list[dict]:
    """Runtime account-state gates: fresh readiness, no unprotected positions,
    no dirty account state, paper mode passed. Each is enforced only when its
    config flag is set, and FAILS CLOSED when the corresponding state value is
    unknown (None).

    `state` keys (all optional; None => unknown => fail closed when required):
      readiness_fresh       -- bool: readiness report exists and is not stale
      unprotected_positions -- int: count of live positions lacking a stop
      account_dirty         -- bool: broker/account in a dirty/inconsistent state
      paper_mode_passed     -- bool: operator marked paper validation passed
    """
    lg = _get(cfg, "live_gates", default={}) or {}
    state = state or {}
    results: list[dict] = []

    def _flag(name):
        return bool(lg.get(name, True))

    if _flag("require_fresh_readiness_report"):
        v = state.get("readiness_fresh")
        results.append(gate("account.readiness_fresh", v is True, v, "true (not stale)",
                            "regenerate reports/live_readiness.json (run analyzer)"))
    if _flag("require_no_unprotected_positions"):
        v = state.get("unprotected_positions")
        results.append(gate("account.unprotected_positions",
                            isinstance(v, (int, float)) and v == 0, v, "== 0",
                            "attach stops / flatten before any live entry"))
    if _flag("require_no_dirty_account_state"):
        v = state.get("account_dirty")
        results.append(gate("account.not_dirty", v is False, v, "false",
                            "reconcile broker vs local state before live"))
    if _flag("require_paper_mode_passed_before_live"):
        v = state.get("paper_mode_passed")
        results.append(gate("account.paper_mode_passed", v is True, v, "true",
                            "complete and sign off paper validation first"))
    return results


def evaluate_extended_gate(stats: Optional[dict], cfg: dict) -> list[dict]:
    """Strict pre-live checks that the bot's legacy evaluate_live_readiness did
    not cover: profit factor, max consecutive losses, per-symbol positive
    expectancy, and per-setup-rank positive expectancy. All fail closed.

    `stats` is the readiness payload (live_readiness.compute_readiness output);
    it must carry profit_factor / max_consecutive_losses / per_symbol / per_rank
    (added by the extended compute_readiness)."""
    lg = _get(cfg, "live_gates", default={}) or {}
    results: list[dict] = []

    if not isinstance(stats, dict):
        return [gate("readiness.stats", False, None, "present",
                     "run the analyzer to produce reports/live_readiness.json")]

    # Profit factor
    min_pf = lg.get("min_profit_factor_before_live", 1.25)
    pf = stats.get("profit_factor")
    results.append(gate("overall.profit_factor",
                        isinstance(pf, (int, float)) and pf >= min_pf,
                        pf, f">= {min_pf} (None=no losses yet)",
                        "raise profit factor over a real sample before going live"))

    # Max consecutive losses
    max_cl = lg.get("max_consecutive_losses", 5)
    cl = stats.get("max_consecutive_losses")
    results.append(gate("overall.max_consecutive_losses",
                        isinstance(cl, (int, float)) and cl <= max_cl,
                        cl, f"<= {max_cl}",
                        "loss streak exceeds limit; investigate strategy/regime"))

    # Per-symbol positive expectancy (only for symbols we intend to trade)
    if bool(lg.get("require_positive_expectancy_by_symbol", True)):
        trade_syms = {s.upper() for s in _get(cfg, "symbols", "trade_symbols", default=[]) or []}
        per_symbol = stats.get("per_symbol") or {}
        for sym in sorted(trade_syms):
            sym_results = evaluate_symbol_readiness(per_symbol.get(sym), sym, cfg)
            # collapse to a single pass/fail line per symbol for the overall gate
            ok = all_ok(sym_results)
            failing = [r["gate"] for r in sym_results if not r["ok"]]
            results.append(gate(f"overall.symbol_ready[{sym}]", ok,
                                "fail:" + ",".join(failing) if failing else "ok",
                                "all per-symbol gates pass",
                                "see per-symbol readiness; keep failing symbols watch-only"))

    # Per-setup-rank positive expectancy (A required; B must stay disabled)
    if bool(lg.get("require_positive_expectancy_by_setup_rank", True)):
        per_rank = stats.get("per_rank") or {}
        # A must pass its gates
        a_results = evaluate_setup_rank_readiness(per_rank.get("A"), "A", cfg)
        results.append(gate("overall.rank_ready[A]", all_ok(a_results),
                            "fail:" + ",".join(r["gate"] for r in a_results if not r["ok"]) or "ok",
                            "all A-tier gates pass",
                            "A-tier not live-ready; keep paper-trading A-tier"))
        # B must remain disabled (config enabled flag False)
        b_enabled = bool(_get(cfg, "per_rank_gates", "B", "enabled", default=False))
        results.append(gate("overall.rank_B_disabled", b_enabled is False,
                            f"B.enabled={b_enabled}", "B.enabled=false",
                            "B-tier must stay disabled until it earns OOS expectancy"))

    return results
