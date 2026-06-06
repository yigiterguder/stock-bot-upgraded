"""Guardrails for promoting a candidate config to a suggestion.

Every rule is explicit and listed in the returned reasons array, so the user
can see *why* a candidate was accepted or rejected. There is no auto-apply.

Rules (all must pass):
  G1  candidate train+test trade count >= MIN_TRADES
  G2  candidate test (out-of-sample) expectancy_r >= baseline test expectancy_r
        (improvement; equal is rejected so we don't churn)
  G3  candidate test max_drawdown <= baseline test max_drawdown * (1 + MDD_TOLERANCE)
  G4  candidate train metrics and test metrics agree in sign
        (no in-sample looks great / out-of-sample loses money)
  G5  candidate profit_factor >= MIN_PROFIT_FACTOR on test set
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple


MIN_TRADES = 50
MDD_TOLERANCE = 0.0       # test MDD must not increase at all
MIN_PROFIT_FACTOR = 1.05


@dataclass
class GuardrailResult:
    accepted: bool
    reasons: List[str]


def validate(
    baseline_test_metrics: dict,
    candidate_train_metrics: dict,
    candidate_test_metrics: dict,
) -> GuardrailResult:
    reasons: List[str] = []

    train_n = int(candidate_train_metrics.get("trade_count", 0))
    test_n = int(candidate_test_metrics.get("trade_count", 0))
    total_n = train_n + test_n

    # G1
    if total_n < MIN_TRADES:
        reasons.append(
            f"FAIL G1: total trades {total_n} < required {MIN_TRADES}"
        )
    else:
        reasons.append(f"PASS G1: total trades {total_n} >= {MIN_TRADES}")

    # G2
    base_exp = _f(baseline_test_metrics.get("expectancy_r"))
    cand_exp = _f(candidate_test_metrics.get("expectancy_r"))
    if cand_exp <= base_exp:
        reasons.append(
            f"FAIL G2: test expectancy {cand_exp:.4f}R <= baseline {base_exp:.4f}R"
        )
    else:
        reasons.append(
            f"PASS G2: test expectancy {cand_exp:.4f}R > baseline {base_exp:.4f}R"
        )

    # G3
    base_mdd = _f(baseline_test_metrics.get("max_drawdown"))
    cand_mdd = _f(candidate_test_metrics.get("max_drawdown"))
    mdd_cap = base_mdd * (1.0 + MDD_TOLERANCE)
    if cand_mdd > mdd_cap:
        reasons.append(
            f"FAIL G3: test MDD {cand_mdd:.2f} > baseline cap {mdd_cap:.2f}"
        )
    else:
        reasons.append(
            f"PASS G3: test MDD {cand_mdd:.2f} <= baseline cap {mdd_cap:.2f}"
        )

    # G4
    train_exp = _f(candidate_train_metrics.get("expectancy_r"))
    if (train_exp > 0) != (cand_exp > 0):
        reasons.append(
            f"FAIL G4: sign mismatch train={train_exp:.4f}R test={cand_exp:.4f}R"
        )
    else:
        reasons.append(
            f"PASS G4: sign consistent train={train_exp:.4f}R test={cand_exp:.4f}R"
        )

    # G5
    pf = candidate_test_metrics.get("profit_factor")
    pf_val = float("inf") if pf == "inf" else _f(pf)
    if pf_val < MIN_PROFIT_FACTOR:
        reasons.append(
            f"FAIL G5: test profit_factor {pf_val:.2f} < required {MIN_PROFIT_FACTOR:.2f}"
        )
    else:
        reasons.append(
            f"PASS G5: test profit_factor {pf_val:.2f} >= {MIN_PROFIT_FACTOR:.2f}"
        )

    accepted = all(r.startswith("PASS") for r in reasons)
    return GuardrailResult(accepted=accepted, reasons=reasons)


def _f(v) -> float:
    if v is None or v == "" or v == "inf":
        return 0.0 if v != "inf" else float("inf")
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0
