"""L2 research layer: backtest pipeline and portfolio review diagnostics."""

from __future__ import annotations

from typing import Any

__all__ = [
    "combo_marginal",
    "combo_marginal_grid",
    "pnl_overlap",
    "run_portfolio_backtest",
    "weight_overlap",
]


def __getattr__(name: str) -> Any:
    if name == "run_portfolio_backtest":
        from .backtest import run_portfolio_backtest

        return run_portfolio_backtest
    if name in {"combo_marginal", "combo_marginal_grid", "pnl_overlap", "weight_overlap"}:
        from .review import portfolio

        return getattr(portfolio, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
