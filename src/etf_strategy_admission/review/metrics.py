"""Small deterministic portfolio metrics."""

from __future__ import annotations

import numpy as np
import pandas as pd


def max_drawdown(nav: pd.Series) -> float:
    values = pd.to_numeric(nav, errors="coerce").dropna()
    if values.empty:
        return 0.0
    return float((values / values.cummax() - 1.0).min())


def metrics(daily: pd.DataFrame, periods_per_year: int = 252) -> dict[str, float]:
    if daily.empty or "net_return" not in daily:
        return {
            "total_return": 0.0,
            "annual_return": 0.0,
            "annual_volatility": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "mean_cash_weight": 0.0,
            "turnover": 0.0,
            "fill_ratio": 1.0,
            "cost_drag": 0.0,
        }
    returns = pd.to_numeric(daily["net_return"], errors="coerce").fillna(0.0)
    nav = pd.Series((1.0 + returns).cumprod())
    total = float(nav.iloc[-1] - 1.0) if not nav.empty else 0.0
    annual = (
        -1.0
        if 1.0 + total <= 0.0
        else float((1.0 + total) ** (periods_per_year / max(len(returns), 1)) - 1.0)
    )
    volatility = float(returns.std(ddof=1) * np.sqrt(periods_per_year)) if len(returns) > 1 else 0.0
    sharpe = float(annual / volatility) if volatility > 0 else 0.0
    downside = returns.where(returns < 0, 0.0).std(ddof=1) * np.sqrt(periods_per_year)
    sortino = float(annual / downside) if downside > 0 else 0.0
    drawdown = max_drawdown(nav)
    calmar = float(annual / abs(drawdown)) if drawdown < 0 else 0.0
    return {
        "total_return": total,
        "annual_return": annual,
        "annual_volatility": volatility,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "max_drawdown": drawdown,
        "mean_cash_weight": float(daily.get("cash_weight", pd.Series(dtype=float)).mean())
        if "cash_weight" in daily
        else 0.0,
        "turnover": float(daily.get("gross_turnover", pd.Series(dtype=float)).sum())
        if "gross_turnover" in daily
        else 0.0,
        "fill_ratio": float(daily.get("fill_ratio", pd.Series([1.0])).mean()),
        "cost_drag": float(
            daily[
                [
                    "commission_return",
                    "exchange_fee_return",
                    "tax_return",
                    "slippage_return",
                    "impact_return",
                    "premium_discount_return",
                ]
            ]
            .abs()
            .sum(axis=1)
            .sum()
        )
        if all(
            column in daily
            for column in (
                "commission_return",
                "exchange_fee_return",
                "tax_return",
                "slippage_return",
                "impact_return",
                "premium_discount_return",
            )
        )
        else 0.0,
    }
