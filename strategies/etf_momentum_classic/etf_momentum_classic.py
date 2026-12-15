"""Classic ETF momentum strategy.

The module intentionally follows the function-oriented shape of the source
research scripts.  Execution, costs and lifecycle decisions remain in core.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    if signal.get("implementation") == "jk2bt_classic_v1":
        return generate_jk2bt_intent(request)
    lookback = int(signal.get("lookback_days", signal.get("window", 20)))
    top_n = max(1, int(signal.get("top_n", 3)))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_rank(prices, universe, lookback)
    cash_w: float | None = None
    if not ranked.empty:
        ranked = ranked[ranked["score_raw"] > 0].nlargest(top_n, "score_raw").copy()
        cap = request.runtime.max_single_etf_weight
        if not ranked.empty and cap is not None and 1.0 / len(ranked) > float(cap) + 1e-9:
            ranked["target_weight"] = float(cap)
            cash_w = max(0.0, 1.0 - float(cap) * len(ranked))
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="signal",
        cash_target_weight=cash_w,
    )


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Reproduce the daily rank/entry rule from JK2BT script 81.

    The original uses the current price against a three-session average around
    the 21-session reference point.  This implementation uses the latest
    available close because admission's primary execution is T+1 open; it does
    not pretend to have an intraday quote.
    """
    signal = request.runtime.signal_config
    lookback = int(signal.get("lookback_days", 21))
    reference_days = int(signal.get("reference_average_days", 3))
    top_n = max(1, int(signal.get("top_n", 1)))
    entry_threshold = float(signal.get("entry_threshold", 0.001))
    exit_threshold = float(signal.get("exit_threshold", -0.001))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_jk2bt_rank(prices, universe, lookback, reference_days)
    if not ranked.empty:
        ranked = ranked[ranked["score_raw"] > entry_threshold].nlargest(top_n, "score_raw")
    warnings: tuple[str, ...] = ()
    if ranked.empty:
        warnings = (f"jk2bt_exit_threshold={exit_threshold}",)
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="jk2bt_rank",
        warnings=warnings,
    )


def get_jk2bt_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
    reference_days: int,
) -> pd.DataFrame:
    if lookback < 1 or reference_days < 1:
        raise ValueError("JK2BT lookback and reference_average_days must be positive")
    rows: list[dict[str, object]] = []
    required = lookback + reference_days + 2
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            prices.loc[prices["security_code"].astype(str).eq(code), "close"].dropna().astype(float)
        )
        if len(values) < required or float(values.iloc[-1]) <= 0:
            continue
        reference = values.iloc[-(lookback + reference_days) : -lookback].mean()
        if not np.isfinite(reference) or reference <= 0:
            continue
        score = float(values.iloc[-1] / reference - 1.0)
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": score,
                "reference_price": float(reference),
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
        if len(values) < lookback or float(values.iloc[0]) <= 0:
            continue
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(values.iloc[-1] / values.iloc[0] - 1.0),
            }
        )
    return pd.DataFrame(rows)
