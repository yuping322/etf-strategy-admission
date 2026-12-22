"""Small deterministic portfolio metrics."""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..core.metrics import TRADING_DAYS_PER_YEAR


def max_drawdown(nav: pd.Series) -> float:
    values = pd.to_numeric(nav, errors="coerce").dropna()
    if values.empty:
        return 0.0
    if (values <= 0.0).any():
        return -1.0
    series = pd.concat([pd.Series([1.0]), values.reset_index(drop=True)], ignore_index=True)
    return float((series / series.cummax() - 1.0).min())


def metrics(
    daily: pd.DataFrame,
    periods_per_year: int = TRADING_DAYS_PER_YEAR,
    *,
    risk_free_rate: float = 0.0,
) -> dict[str, float]:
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
    sharpe = float((annual - risk_free_rate) / volatility) if volatility > 0 else 0.0
    rf_per_period = float(risk_free_rate) / max(periods_per_year, 1)
    downside_diff = np.minimum(returns.to_numpy(dtype=float) - rf_per_period, 0.0)
    downside = (
        float(np.sqrt(np.mean(downside_diff**2)) * np.sqrt(periods_per_year))
        if len(returns) > 1
        else 0.0
    )
    sortino = float((annual - risk_free_rate) / downside) if downside > 0 else 0.0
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
        "mean_cash_weight": (
            float(val)
            if "cash_weight" in daily
            and pd.notna(val := pd.to_numeric(daily["cash_weight"], errors="coerce").mean())
            else 0.0
        ),
        "turnover": float(
            pd.to_numeric(daily.get("gross_turnover", pd.Series(dtype=float)), errors="coerce")
            .fillna(0.0)
            .sum()
        )
        if "gross_turnover" in daily
        else 0.0,
        "fill_ratio": (
            float(fr)
            if "fill_ratio" in daily
            and pd.notna(fr := pd.to_numeric(daily["fill_ratio"], errors="coerce").mean())
            else 1.0
        ),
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
