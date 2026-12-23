"""Multi-strategy portfolio synthesis, hard risk limits, and net execution (F-06)."""

from __future__ import annotations

from typing import Any

from .aggregator import (
    PortfolioAggregationResult,
    PortfolioAllocator,
    PortfolioPolicy,
    PortfolioRiskLimits,
    RiskBreachRecord,
    StrategyWeightSpec,
    load_portfolio_policy,
)
from .enhancements import (
    apply_rank_hysteresis,
    apply_vol_target_bond_overlay,
    compute_absorption_ratio_zscore,
    compute_hrp_weights,
    compute_meta_strategy_weights,
)

__all__ = [
    "PortfolioAggregationResult",
    "PortfolioAllocator",
    "PortfolioPolicy",
    "PortfolioRiskLimits",
    "RiskBreachRecord",
    "StrategyWeightSpec",
    "apply_rank_hysteresis",
    "apply_vol_target_bond_overlay",
    "compute_absorption_ratio_zscore",
    "compute_hrp_weights",
    "compute_meta_strategy_weights",
    "load_portfolio_policy",
    "run_portfolio_backtest",
]


def __getattr__(name: str) -> Any:
    if name == "run_portfolio_backtest":
        from .backtest import run_portfolio_backtest

        return run_portfolio_backtest
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
