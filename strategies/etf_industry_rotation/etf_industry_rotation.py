"""ETF industry/group rotation."""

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
    if signal.get("implementation") == "jk2bt_industry_bbi_v1":
        return generate_jk2bt_intent(request)
    lookback = int(signal.get("lookback_days", 20))
    group_count = max(1, int(signal.get("group_count", 3)))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_rank(prices, universe, lookback, group_count)
    return make_target_portfolio(request, ranked, observations=ranked, rebalance_reason="signal")


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Implement the weekly 11:15 industry BBI rotation and cash ETF fallback."""
    signal = request.runtime.signal_config
    try:
        intraday = request.data.dataset("etf_market_intraday")
        index_frame = request.data.dataset("index_market_daily")
    except KeyError:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("INDUSTRY_INTRADAY_AND_INDEX_DATA_REQUIRED",),
        )
    universe = request.data.universe()
    windows = tuple(int(item) for item in signal.get("bbi_windows", [21, 34, 55, 89]))
    ranked = get_intraday_group_rank(
        intraday,
        universe,
        windows,
        str(signal.get("bar_frequency", "30m")),
    )
    gate = broad_market_gate(index_frame)
    if ranked.empty:
        return make_target_portfolio(
            request,
            ranked,
            observations=ranked,
            rebalance_reason="jk2bt_industry_bbi",
            status="NO_SIGNAL",
            reason_codes=("INDUSTRY_HISTORY_INSUFFICIENT",),
        )
    if not gate["risk_on"]:
        defensive = str(signal.get("defensive_asset", ""))
        fallback = ranked.loc[ranked["security_code"].eq(defensive)].copy()
        if fallback.empty:
            fallback = universe.loc[universe["security_code"].astype(str).eq(defensive)].copy()
            if not fallback.empty:
                fallback["score_raw"] = 0.0
        return make_target_portfolio(
            request,
            fallback,
            observations=ranked,
            rebalance_reason="jk2bt_defensive_fallback",
            status="READY" if not fallback.empty else "NO_SIGNAL",
            reason_codes=() if not fallback.empty else ("DEFENSIVE_ASSET_UNAVAILABLE",),
        )
    if ranked.empty:
        return make_target_portfolio(
            request,
            ranked,
            observations=ranked,
            status="NO_SIGNAL",
            reason_codes=("INDUSTRY_GROUPS_UNAVAILABLE",),
        )
    groups = (
        ranked.groupby("group")["score_raw"]
        .mean()
        .nlargest(max(1, int(signal.get("group_count", 1))))
    )
    selected = ranked.loc[ranked["group"].isin(groups.index)].copy()
    selected = (
        selected.sort_values(["group", "score_raw"], ascending=[True, False])
        .groupby("group", as_index=False)
        .head(1)
    )
    selected["gate_state"] = "RISK_ON"
    return make_target_portfolio(
        request,
        selected,
        observations=ranked,
        rebalance_reason="jk2bt_industry_bbi",
    )


def get_intraday_group_rank(
    frame: pd.DataFrame,
    universe: pd.DataFrame,
    windows: tuple[int, ...],
    frequency: str,
) -> pd.DataFrame:
    if not windows or min(windows) < 1:
        raise ValueError("BBI windows must be positive")
    required = max(windows)
    current = frame.copy()
    if "frequency" in current.columns:
        current = current.loc[current["frequency"].astype(str).eq(frequency)]
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            current.loc[current["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .get("close", pd.Series(dtype=float))
            .dropna()
            .astype(float)
        )
        if len(values) < required or values.iloc[-1] <= 0:
            continue
        bbi = float(np.mean([values.rolling(window).mean().iloc[-1] for window in windows]))
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "group": str(meta["tracking_index_id"]),
                "score_raw": float(values.iloc[-1] / bbi - 1.0) if bbi > 0 else -1.0,
            }
        )
    return pd.DataFrame(rows)


def broad_market_gate(frame: pd.DataFrame) -> dict[str, object]:
    if not {"trade_date", "security_code", "close"}.issubset(frame.columns):
        raise ValueError("index_market_daily requires trade_date, security_code and close")
    grouped = frame.sort_values("trade_date").groupby("security_code")["close"]
    returns = grouped.last() / grouped.first() - 1.0
    best = float(returns.max()) if not returns.empty else float("nan")
    return {"risk_on": bool(np.isfinite(best) and best > 0), "market_best_return": best}


def get_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
    group_count: int,
) -> pd.DataFrame:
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
    if not rows:
        return pd.DataFrame()
    candidates = pd.DataFrame(rows)
    candidates["group"] = candidates["tracking_index_id"].astype(str)
    groups = candidates.groupby("group")["score_raw"].mean().nlargest(group_count)
    return (
        candidates[candidates["group"].isin(groups.index)]
        .sort_values(["group", "score_raw", "security_code"], ascending=[True, False, True])
        .groupby("group", as_index=False)
        .head(1)
    )
