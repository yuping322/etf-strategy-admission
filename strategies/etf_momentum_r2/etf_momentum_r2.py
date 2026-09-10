"""ETF momentum weighted by log-price regression R-squared."""

from __future__ import annotations

from math import isfinite

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    if signal.get("implementation") == "jk2bt_r2_v1":
        return generate_jk2bt_intent(request)
    lookback = int(signal.get("lookback_days", 20))
    top_n = max(1, int(signal.get("top_n", 3)))
    if lookback < 2:
        raise ValueError("lookback_days must be at least 2")
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_rank(prices, universe, lookback)
    if not ranked.empty:
        ranked = ranked[ranked["score_raw"] > 0].nlargest(top_n, "score_raw")
    return make_target_portfolio(request, ranked, observations=ranked, rebalance_reason="signal")


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Use JK2BT's annualized-return times log-price R² score."""
    signal = request.runtime.signal_config
    lookback = int(signal.get("lookback_days", 34))
    top_n = max(1, int(signal.get("top_n", 3)))
    annualization = float(signal.get("annualization_sessions", 250))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_jk2bt_rank(prices, universe, lookback, annualization)
    if not ranked.empty:
        ranked = ranked[ranked["score_raw"] > 0].nlargest(top_n, "score_raw")
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="jk2bt_r2_rank",
    )


def get_jk2bt_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
    annualization_sessions: float,
) -> pd.DataFrame:
    if lookback < 2 or annualization_sessions <= 0:
        raise ValueError("JK2BT R2 parameters are invalid")
    rows: list[dict[str, object]] = []
    x = np.arange(lookback, dtype=float)
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            prices.loc[prices["security_code"].astype(str).eq(code), "close"]
            .dropna()
            .tail(lookback)
            .astype(float)
        )
        if len(values) < lookback or (values <= 0).any():
            continue
        log_values = np.log(values.to_numpy())
        slope, intercept = np.polyfit(x, log_values, 1)
        fitted = slope * x + intercept
        total = float(np.sum((log_values - log_values.mean()) ** 2))
        r2 = max(0.0, 1.0 - float(np.sum((log_values - fitted) ** 2)) / total) if total else 0.0
        annualized_return = float(np.exp(slope * annualization_sessions) - 1.0)
        score = annualized_return * r2
        if np.isfinite(score):
            rows.append(
                {
                    "security_code": code,
                    "sleeve": meta["sleeve"],
                    "tracking_index_id": meta["tracking_index_id"],
                    "clone_group_id": meta["clone_group_id"],
                    "score_raw": score,
                    "r2": r2,
                    "annualized_return": annualized_return,
                }
            )
    return pd.DataFrame(rows)


def get_rank(prices: pd.DataFrame, universe: pd.DataFrame, lookback: int) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            prices.loc[prices["security_code"].astype(str).eq(code), "close"]
            .dropna()
            .tail(lookback)
        )
        if len(values) < lookback:
            continue
        window = values.astype(float).to_numpy()
        if (window <= 0).any():
            continue
        x = np.arange(lookback, dtype=float)
        log_y = np.log(window)
        slope, intercept = np.polyfit(x, log_y, 1)
        fitted = slope * x + intercept
        total = float(np.sum((log_y - log_y.mean()) ** 2))
        r2 = 1.0 - float(np.sum((log_y - fitted) ** 2)) / total if total > 0 else 0.0
        trailing_return = float(window[-1] / window[0] - 1.0)
        score = trailing_return * max(r2, 0.0)
        if isfinite(score):
            rows.append(
                {
                    "security_code": code,
                    "sleeve": meta["sleeve"],
                    "tracking_index_id": meta["tracking_index_id"],
                    "clone_group_id": meta["clone_group_id"],
                    "score_raw": score,
                    "r2": r2,
                    "trailing_return": trailing_return,
                }
            )
    return pd.DataFrame(rows)
