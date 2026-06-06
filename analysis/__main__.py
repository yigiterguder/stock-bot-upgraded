"""CLI entry: `python -m analysis <subcommand>`.

Subcommands:
  analyze   build report.json from journals
  suggest   print human-readable suggestions from a report
  optimize  run a param sweep using a user-provided backtest_fn

The optimizer is intentionally not invokable without a backtest module,
because there is no generic backtest engine here — strategy-specific code
must stay where it lives.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from typing import Optional

from . import optimizer, suggestion_engine
from .analyzer import analyze, write_report
from .trade_loader import load_rejections, load_trades


def cmd_analyze(args) -> int:
    trades = load_trades(args.closed) if args.closed else []
    rejs = load_rejections(args.journal) if args.journal else []
    report = analyze(trades, rejs)
    if args.out:
        write_report(report, args.out)
        print(f"[analyze] wrote {args.out}")
    else:
        print(json.dumps(report, indent=2, default=str))
    return 0


def cmd_suggest(args) -> int:
    with open(args.report, "r", encoding="utf-8") as f:
        report = json.load(f)
    suggestions = suggestion_engine.suggest(report)
    print(suggestion_engine.render_text(suggestions))
    return 0


def cmd_optimize(args) -> int:
    with open(args.config, "r", encoding="utf-8") as f:
        base_config = json.load(f)
    with open(args.grid, "r", encoding="utf-8") as f:
        grid = json.load(f)

    backtest_fn = _load_callable(args.backtest)

    windows = optimizer.make_walk_forward_windows(
        history_start=args.history_start,
        history_end=args.history_end,
        train_days=args.train_days,
        test_days=args.test_days,
        step_days=args.step_days,
    )
    if not windows:
        print("[optimize] no walk-forward windows produced — check date range "
              "and train/test_days", file=sys.stderr)
        return 2

    results = optimizer.run_walk_forward(base_config, grid, windows, backtest_fn)
    report_path, suggested_path = optimizer.write_optimization_report(
        base_config, results, args.out_dir
    )
    print(f"[optimize] report: {report_path}")
    if suggested_path:
        print(f"[optimize] suggested_config: {suggested_path}")
    else:
        print("[optimize] no candidate passed guardrails — no suggestion written")
    return 0


def _load_callable(spec: str):
    """Load a callable from 'package.module:function'."""
    if ":" not in spec:
        raise SystemExit(f"--backtest must be 'module:function', got {spec!r}")
    mod_path, func_name = spec.split(":", 1)
    mod = importlib.import_module(mod_path)
    fn = getattr(mod, func_name, None)
    if fn is None or not callable(fn):
        raise SystemExit(f"{spec!r} is not a callable")
    return fn


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="analysis")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_an = sub.add_parser("analyze", help="build report from journals")
    p_an.add_argument("--journal", help="execution_journal_*.csv")
    p_an.add_argument("--closed", help="closed_trades.csv")
    p_an.add_argument("--out", help="write report to this path")
    p_an.set_defaults(func=cmd_analyze)

    p_sg = sub.add_parser("suggest", help="suggestions from a report")
    p_sg.add_argument("--report", required=True)
    p_sg.set_defaults(func=cmd_suggest)

    p_op = sub.add_parser("optimize", help="walk-forward param sweep")
    p_op.add_argument("--config", required=True, help="base strategy_config.json")
    p_op.add_argument("--grid", required=True, help="param grid json")
    p_op.add_argument("--backtest", required=True,
                      help="dotted callable, e.g. 'mybt:run' returning List[Trade]")
    p_op.add_argument("--history-start", required=True)
    p_op.add_argument("--history-end", required=True)
    p_op.add_argument("--train-days", type=int, default=120)
    p_op.add_argument("--test-days", type=int, default=30)
    p_op.add_argument("--step-days", type=int, default=None)
    p_op.add_argument("--out-dir", default="optimization_runs/latest")
    p_op.set_defaults(func=cmd_optimize)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
