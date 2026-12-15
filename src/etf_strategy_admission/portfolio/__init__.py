"""Multi-strategy portfolio synthesis, hard risk limits, and net execution (F-06)."""

from .aggregator import (
    PortfolioAggregationResult,
    PortfolioAllocator,
    PortfolioPolicy,
    PortfolioRiskLimits,
    RiskBreachRecord,
    StrategyWeightSpec,
    load_portfolio_policy,
)

__all__ = [
    "PortfolioAggregationResult",
    "PortfolioAllocator",
    "PortfolioPolicy",
    "PortfolioRiskLimits",
    "RiskBreachRecord",
    "StrategyWeightSpec",
    "load_portfolio_policy",
    "run_portfolio_backtest",
]
from .backtest import run_portfolio_backtest
