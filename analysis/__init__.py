"""Self-improvement analysis package for the 1h stock bot.

This package is *offline only*. Nothing in here is allowed to:
  - import or call live trading paths
  - modify strategy_config.json
  - place, cancel, or replace orders

Modules:
  trade_loader      load trades + rejections from journal/ledger
  analyzer          compute expectancy/win-rate/profit-factor + breakdowns
  optimizer         param-sweep with walk-forward and guardrails
  suggestion_engine human-readable recommendations from analyzer output
  guardrails        accept/reject a candidate config vs. baseline
"""
