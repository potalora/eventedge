"""Descriptive fixed-benchmark research diagnostics on one validated scenario book."""
from __future__ import annotations

import math

from .benchmark_inference import benchmark_returns, paired_excess


_FIXED_ETFS = ("SPY", "BIL", "VTI", "VT")
_SECONDARY_EQUITY_ETFS = ("VTI", "VT")


def _secondary_comparison(comparison: dict) -> dict:
    """Secondary intervals are descriptive, never an acceptance decision."""
    return {
        **comparison,
        "annualized_hurdle": 0.0,
        "primary_acceptance_criterion": False,
        "decision": "descriptive_only",
        "decision_reason": "fixed_secondary_benchmark_not_acceptance_criterion",
    }


def _unavailable(reason: str, **details) -> dict:
    return dict(status="insufficient_evidence", reason=reason, **details)


def research_diagnostics(series: dict) -> dict:
    """Compute fixed-ETF paired benchmark diagnostics from retained snapshots."""
    history = series.get("net_equity_history", [])
    result = {
        "benchmark_comparison_policy": {
            "primary": "SPY",
            "primary_annualized_hurdle": 0.05,
            "secondary_equity": list(_SECONDARY_EQUITY_ETFS),
            "cash_diagnostic": "BIL",
            "selection_policy": "fixed_ex_ante_no_winner_selection",
        },
        "benchmark_excess_uncertainty": {
            symbol: (
                _secondary_comparison(_unavailable("matched_total_return_benchmarks_required"))
                if symbol in _SECONDARY_EQUITY_ETFS
                else _unavailable("matched_total_return_benchmarks_required")
            )
            for symbol in _FIXED_ETFS
        },
        "aggregation_prohibited": True,
    }
    if len(history) < 2:
        return result
    values = [float(row["net_equity"]) for row in history]
    if any(not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError("research diagnostics require positive finite accepted equity")
    returns = [current / previous - 1 for previous, current in zip(values, values[1:])]
    benchmarks = series.get("benchmarks") or {}
    # Validate each ETF on the same retained dates and its own adjustment basis.
    # A legacy or missing symbol cannot erase evidence for another fixed ETF.
    matched = {
        symbol: benchmark_returns(history, benchmarks.get(symbol, []))
        for symbol in _FIXED_ETFS
    }
    for symbol, observations in matched.items():
        if observations is not None:
            comparison = paired_excess(returns, observations, hurdle=0.05 if symbol == "SPY" else 0.0)
            comparison["total_excess_return"] = math.prod(1 + value for value in returns) - math.prod(
                1 + value for value in observations
            )
            result["benchmark_excess_uncertainty"][symbol] = (
                _secondary_comparison(comparison) if symbol in _SECONDARY_EQUITY_ETFS else comparison
            )
    return result
