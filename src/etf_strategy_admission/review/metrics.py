"""Small deterministic portfolio metrics."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from ..core.metrics import TRADING_DAYS_PER_YEAR, max_drawdown
from ..core.parsing import normalize_trade_date


def metrics(
    daily: pd.DataFrame,
    periods_per_year: int = TRADING_DAYS_PER_YEAR,
    *,
    risk_free_rate: float = 0.0,
) -> dict[str, float]:
    if periods_per_year <= 0:
        raise ValueError(f"periods_per_year must be > 0, got {periods_per_year}")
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
    ordered = daily
    if "trade_date" in daily.columns and len(daily) > 1:
        ordered = daily.assign(_td_sort=normalize_trade_date(daily["trade_date"])).sort_values(
            "_td_sort", kind="mergesort"
        )
    returns = (
        pd.to_numeric(ordered["net_return"], errors="coerce")
        .replace([np.inf, -np.inf], np.nan)
        .fillna(0.0)
    )
    nav = pd.Series((1.0 + returns).cumprod())
    total_raw = float(nav.iloc[-1] - 1.0) if not nav.empty else 0.0
    total = total_raw if math.isfinite(total_raw) else 0.0
    if 1.0 + total <= 0.0:
        annual_raw = -1.0
    else:
        try:
            annual_raw = float((1.0 + total) ** (periods_per_year / max(len(returns), 1)) - 1.0)
        except OverflowError:
            annual_raw = float("inf")
    annual = annual_raw if math.isfinite(annual_raw) else 0.0
    vol_raw = float(returns.std(ddof=1) * np.sqrt(periods_per_year)) if len(returns) > 1 else 0.0
    volatility = vol_raw if math.isfinite(vol_raw) else 0.0
    sharpe_raw = float((annual - risk_free_rate) / volatility) if volatility > 0 else 0.0
    sharpe = sharpe_raw if math.isfinite(sharpe_raw) else 0.0
    rf_per_period = float(risk_free_rate) / max(periods_per_year, 1)
    downside_diff = np.minimum(returns.to_numpy(dtype=float) - rf_per_period, 0.0)
    downside_raw = (
        float(np.sqrt(np.mean(downside_diff**2)) * np.sqrt(periods_per_year))
        if len(returns) > 1
        else 0.0
    )
    downside = downside_raw if math.isfinite(downside_raw) else 0.0
    sortino_raw = float((annual - risk_free_rate) / downside) if downside > 0 else 0.0
    sortino = sortino_raw if math.isfinite(sortino_raw) else 0.0
    drawdown = max_drawdown(nav)
    calmar_raw = float(annual / abs(drawdown)) if drawdown < 0 else 0.0
    calmar = calmar_raw if math.isfinite(calmar_raw) else 0.0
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
            and pd.notna(
                val := pd.to_numeric(daily["cash_weight"], errors="coerce")
                .replace([np.inf, -np.inf], np.nan)
                .mean()
            )
            and math.isfinite(float(val))
            else 0.0
        ),
        "turnover": (
            float(tv)
            if "gross_turnover" in daily
            and math.isfinite(
                tv := float(
                    pd.to_numeric(daily["gross_turnover"], errors="coerce")
                    .replace([np.inf, -np.inf], np.nan)
                    .fillna(0.0)
                    .sum()
                )
            )
            else 0.0
        ),
        "fill_ratio": (
            float(fr)
            if "fill_ratio" in daily
            and pd.notna(
                fr := pd.to_numeric(daily["fill_ratio"], errors="coerce")
                .replace([np.inf, -np.inf], np.nan)
                .mean()
            )
            and math.isfinite(float(fr))
            else 1.0
        ),
        "cost_drag": (
            float(cd)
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
            and math.isfinite(
                cd := float(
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
                    .apply(pd.to_numeric, errors="coerce")
                    .replace([np.inf, -np.inf], np.nan)
                    .fillna(0.0)
                    .abs()
                    .sum(axis=1)
                    .sum()
                )
            )
            else 0.0
        ),
    }
