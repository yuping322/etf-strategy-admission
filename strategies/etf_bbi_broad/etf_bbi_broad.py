"""Broad ETF BBI trend selection."""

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
    if signal.get("implementation") == "jk2bt_bbi_broad_v1":
        return generate_jk2bt_intent(request)
    windows = tuple(int(item) for item in signal.get("bbi_windows", [3, 6, 12, 24]))
    top_n = max(1, int(signal.get("top_n", 3)))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_rank(prices, universe, windows)
    if not ranked.empty:
        ranked = ranked[ranked["score_raw"] > 0].nlargest(top_n, "score_raw")
    cash_w: float | None = None
    if not ranked.empty:
        ranked = ranked.copy()
        ranked["gate_state"] = "RISK_ON"
        cap = request.runtime.max_single_etf_weight
        if cap is not None and 1.0 / len(ranked) > float(cap) + 1e-9:
            ranked["target_weight"] = float(cap)
            cash_w = max(0.0, 1.0 - float(cap) * len(ranked))
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="gate",
        cash_target_weight=cash_w,
    )


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Implement the 30-minute BBI broad-index gate from source 85."""
    signal = request.runtime.signal_config
    try:
        intraday = request.data.dataset("etf_market_intraday")
        index_frame = request.data.dataset("index_market_daily")
    except KeyError:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("BBI_INTRADAY_AND_INDEX_DATA_REQUIRED",),
        )
    windows = tuple(int(item) for item in signal.get("bbi_windows", [21, 34, 55, 89]))
    universe = request.data.universe()
    ranked = get_intraday_rank(intraday, universe, windows, str(signal.get("bar_frequency", "30m")))
    gate = broad_market_gate(index_frame)
    if ranked.empty:
        return make_target_portfolio(
            request,
            ranked,
            observations=ranked,
            rebalance_reason="jk2bt_bbi_rank",
            status="NO_SIGNAL",
            reason_codes=("BBI_HISTORY_INSUFFICIENT",),
        )
    if not gate["risk_on"]:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=ranked.assign(**gate) if not ranked.empty else pd.DataFrame([gate]),
            rebalance_reason="jk2bt_bbi_gate",
            status="NO_SIGNAL",
            reason_codes=("BROAD_MARKET_GATE_OFF",),
        )
    ranked = ranked[ranked["score_raw"] > 0].nlargest(
        max(1, int(signal.get("top_n", 1))), "score_raw"
    )
    if not ranked.empty:
        ranked["gate_state"] = "RISK_ON"
        ranked["gate_id"] = "bbi_v1"
        ranked["gate_version"] = "v1"
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="jk2bt_bbi_rank",
    )


def get_intraday_rank(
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
        score = float(values.iloc[-1] / bbi - 1.0) if bbi > 0 else -1.0
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": score,
                "bbi": bbi,
            }
        )
    return pd.DataFrame(rows)


def broad_market_gate(frame: pd.DataFrame) -> dict[str, object]:
    if not {"trade_date", "security_code", "close"}.issubset(frame.columns):
        raise ValueError("index_market_daily requires trade_date, security_code and close")
    ordered = frame.sort_values("trade_date")
    grouped = ordered.groupby("security_code", sort=True)["close"]
    returns = grouped.last() / grouped.first() - 1.0
    best = float(returns.max()) if not returns.empty else float("nan")
    return {"risk_on": bool(np.isfinite(best) and best > 0), "market_best_return": best}


def get_rank(
    prices: pd.DataFrame, universe: pd.DataFrame, windows: tuple[int, ...]
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    required_sessions = max(windows)
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = prices.loc[prices["security_code"].astype(str).eq(code), "close"].dropna()
        if len(values) < required_sessions:
            continue
        bbi = float(np.mean([values.rolling(window).mean().iloc[-1] for window in windows]))
        score = float(values.iloc[-1] / bbi - 1.0) if bbi > 0 else -1.0
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": score,
            }
        )
    return pd.DataFrame(rows)
