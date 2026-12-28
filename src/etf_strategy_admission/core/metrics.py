"""Canonical risk and performance metric primitives."""

from __future__ import annotations

import numpy as np
import pandas as pd

TRADING_DAYS_PER_YEAR: int = 252
ASHARE_TRADING_DAYS_PER_YEAR: int = 243


def _validate_trading_days(trading_days_per_year: int) -> int:
    if trading_days_per_year <= 0:
        raise ValueError(f"trading_days_per_year must be > 0, got {trading_days_per_year}")
    return int(trading_days_per_year)


def annualized_volatility(
    returns: pd.Series,
    *,
    trading_days_per_year: int = TRADING_DAYS_PER_YEAR,
    ddof: int = 1,
) -> float:
    """Return annualized sample volatility from a periodic return series."""
    periods = _validate_trading_days(trading_days_per_year)
    values = pd.to_numeric(returns, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
    if len(values) <= max(ddof, 1):
        return 0.0
    vol = float(values.std(ddof=ddof) * np.sqrt(periods))
    return vol if np.isfinite(vol) else 0.0


def sharpe_ratio(
    returns: pd.Series,
    *,
    risk_free_rate: float = 0.0,
    trading_days_per_year: int = TRADING_DAYS_PER_YEAR,
    ddof: int = 1,
) -> float:
    """Return annualized Sharpe ratio from a periodic return series."""
    periods = _validate_trading_days(trading_days_per_year)
    values = pd.to_numeric(returns, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
    if len(values) <= max(ddof, 1):
        return 0.0
    rf_per_period = float(risk_free_rate) / periods
    excess = values - rf_per_period
    vol = float(excess.std(ddof=ddof))
    if not np.isfinite(vol) or vol <= 0.0:
        return 0.0
    ratio = float((excess.mean() / vol) * np.sqrt(periods))
    return ratio if np.isfinite(ratio) else 0.0


def max_drawdown(nav: pd.Series) -> float:
    """Return maximum peak-to-trough drawdown (<= 0.0) from a NAV series anchored at 1.0."""
    values = pd.to_numeric(nav, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
    if values.empty:
        return 0.0
    if (values <= 0.0).any():
        return -1.0
    series = pd.concat([pd.Series([1.0]), values.reset_index(drop=True)], ignore_index=True)
    return float((series / series.cummax() - 1.0).min())


def return_drawdown(returns: pd.Series) -> float:
    """Positive drawdown magnitude, starting each return window at NAV 1."""
    values = pd.to_numeric(returns, errors="coerce").dropna()
    if values.empty:
        return 0.0
    if not np.isfinite(values).all() or (values <= -1.0).any():
        return 1.0
    # Use log wealth to avoid overflow on long windows.
    log_nav = np.cumsum(np.log1p(values.to_numpy(dtype=float)))
    peak = np.maximum.accumulate(np.maximum(log_nav, 0.0))
    return float(-np.expm1(np.min(log_nav - peak)))


__all__ = [
    "ASHARE_TRADING_DAYS_PER_YEAR",
    "TRADING_DAYS_PER_YEAR",
    "annualized_volatility",
    "max_drawdown",
    "return_drawdown",
    "sharpe_ratio",
]
