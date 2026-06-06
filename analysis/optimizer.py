"""Parameter Optimization Engine — offline only.

The optimizer is a thin orchestrator. It does NOT contain strategy logic.
The user supplies a `backtest_fn(config, train_window, test_window) -> trades`
callable. This is deliberate: I won't pretend to ship a parallel backtest
engine that re-implements your strategy. Wiring is in README_self_improve.md.

Modes:
  walk_forward  N anchored or rolling windows; metrics averaged across folds
  train_test    single contiguous train/test split

Output: writes a JSON report and `suggested_config.json` containing the
*best candidate that passed the guardrails*. If no candidate passes, the
suggested file is not written. The active config is never modified.
"""
from __future__ import annotations

import copy
import datetime
import itertools
import json
import os
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import guardrails
from .analyzer import analyze
from .trade_loader import Trade


# A backtest_fn must accept (config_dict, start_iso, end_iso) and return
# a list[Trade]. start/end are ISO-8601 datetime strings (UTC).
BacktestFn = Callable[[dict, str, str], List[Trade]]


@dataclass
class WalkForwardWindow:
    train_start: str
    train_end: str
    test_start: str
    test_end: str


@dataclass
class CandidateResult:
    config_overrides: dict
    train_metrics: dict
    test_metrics: dict
    guardrails_accepted: bool
    guardrails_reasons: List[str] = field(default_factory=list)


def make_walk_forward_windows(
    history_start: str,
    history_end: str,
    train_days: int,
    test_days: int,
    step_days: Optional[int] = None,
) -> List[WalkForwardWindow]:
    """Build rolling walk-forward windows. step defaults to test_days (no overlap)."""
    step = step_days or test_days
    start = _parse(history_start)
    end = _parse(history_end)
    windows: List[WalkForwardWindow] = []
    cur = start
    while True:
        train_end = cur + datetime.timedelta(days=train_days)
        test_end = train_end + datetime.timedelta(days=test_days)
        if test_end > end:
            break
        windows.append(WalkForwardWindow(
            train_start=_iso(cur),
            train_end=_iso(train_end),
            test_start=_iso(train_end),
            test_end=_iso(test_end),
        ))
        cur = cur + datetime.timedelta(days=step)
    return windows


def expand_param_grid(grid: Dict[str, List]) -> List[dict]:
    """Cartesian product of {dotted.path -> [values]} into a list of overrides."""
    if not grid:
        return [{}]
    keys = list(grid.keys())
    value_lists = [grid[k] for k in keys]
    return [
        dict(zip(keys, combo))
        for combo in itertools.product(*value_lists)
    ]


def apply_overrides(base_config: dict, overrides: dict) -> dict:
    """Apply dotted-path overrides to a deep-copy of base_config."""
    cfg = copy.deepcopy(base_config)
    for dotted, value in overrides.items():
        parts = dotted.split(".")
        node = cfg
        for p in parts[:-1]:
            if p not in node or not isinstance(node[p], dict):
                node[p] = {}
            node = node[p]
        node[parts[-1]] = value
    return cfg


def run_walk_forward(
    base_config: dict,
    param_grid: Dict[str, List],
    windows: List[WalkForwardWindow],
    backtest_fn: BacktestFn,
) -> List[CandidateResult]:
    """Run every candidate across every window. Aggregate train/test metrics."""
    candidates = expand_param_grid(param_grid)
    results: List[CandidateResult] = []

    # Establish baseline (no overrides) test metrics for guardrails.
    baseline_test_trades = _aggregate_test(backtest_fn, base_config, windows)
    baseline_test_metrics = analyze(baseline_test_trades)["overall"]

    for overrides in candidates:
        cand_cfg = apply_overrides(base_config, overrides)
        train_trades, test_trades = [], []
        for w in windows:
            train_trades.extend(backtest_fn(cand_cfg, w.train_start, w.train_end))
            test_trades.extend(backtest_fn(cand_cfg, w.test_start, w.test_end))

        train_metrics = analyze(train_trades)["overall"]
        test_metrics = analyze(test_trades)["overall"]

        gr = guardrails.validate(
            baseline_test_metrics=baseline_test_metrics,
            candidate_train_metrics=train_metrics,
            candidate_test_metrics=test_metrics,
        )
        results.append(CandidateResult(
            config_overrides=overrides,
            train_metrics=train_metrics,
            test_metrics=test_metrics,
            guardrails_accepted=gr.accepted,
            guardrails_reasons=gr.reasons,
        ))
    return results


def pick_best(results: List[CandidateResult]) -> Optional[CandidateResult]:
    """Best = passed guardrails AND highest test expectancy_r. Tiebreak: lower MDD."""
    accepted = [r for r in results if r.guardrails_accepted]
    if not accepted:
        return None
    accepted.sort(
        key=lambda r: (
            -float(r.test_metrics.get("expectancy_r", 0.0) or 0.0),
            float(r.test_metrics.get("max_drawdown", 0.0) or 0.0),
        )
    )
    return accepted[0]


def write_optimization_report(
    base_config: dict,
    results: List[CandidateResult],
    out_dir: str,
) -> Tuple[str, Optional[str]]:
    """Write report.json and (if a candidate passed) suggested_config.json.

    Returns (report_path, suggested_path_or_None).
    Never overwrites strategy_config.json.
    """
    os.makedirs(out_dir, exist_ok=True)

    report = {
        "generated_at": _iso(datetime.datetime.now(datetime.timezone.utc)),
        "candidates": [
            {
                "overrides": r.config_overrides,
                "train_metrics": r.train_metrics,
                "test_metrics": r.test_metrics,
                "guardrails_accepted": r.guardrails_accepted,
                "guardrails_reasons": r.guardrails_reasons,
            }
            for r in results
        ],
    }
    report_path = os.path.join(out_dir, "optimization_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, sort_keys=True, default=str)

    best = pick_best(results)
    suggested_path = None
    if best is not None:
        suggested = apply_overrides(base_config, best.config_overrides)
        suggested.setdefault("_meta", {})
        suggested["_meta"]["source"] = "optimizer"
        suggested["_meta"]["overrides_applied"] = best.config_overrides
        suggested["_meta"]["train_metrics"] = best.train_metrics
        suggested["_meta"]["test_metrics"] = best.test_metrics
        suggested["_meta"]["guardrails_reasons"] = best.guardrails_reasons
        suggested_path = os.path.join(out_dir, "suggested_config.json")
        with open(suggested_path, "w", encoding="utf-8") as f:
            json.dump(suggested, f, indent=2, sort_keys=True)
    return report_path, suggested_path


# ---- helpers ----------------------------------------------------------

def _aggregate_test(
    backtest_fn: BacktestFn,
    cfg: dict,
    windows: List[WalkForwardWindow],
) -> List[Trade]:
    out: List[Trade] = []
    for w in windows:
        out.extend(backtest_fn(cfg, w.test_start, w.test_end))
    return out


def _parse(s: str) -> datetime.datetime:
    s2 = s.replace("Z", "+00:00")
    dt = datetime.datetime.fromisoformat(s2)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")
