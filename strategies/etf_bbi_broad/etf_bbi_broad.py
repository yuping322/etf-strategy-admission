"""Broad ETF BBI trend selection."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _top_deterministic(frame: pd.DataFrame, top_n: int) -> pd.DataFrame:
    if frame.empty:
        return frame
    return (
        frame.sort_values(["score_raw", "security_code"], ascending=[False, True])
        .head(top_n)
        .copy()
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
        ranked = _top_deterministic(ranked[ranked["score_raw"] > 0], top_n)
    if not ranked.empty:
        ranked["gate_state"] = "RISK_ON"
    return make_target_portfolio(request, ranked, observations=ranked, rebalance_reason="gate")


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
    gate_window = max(2, int(signal.get("market_gate_window", 20)))
    universe = request.data.universe()
    ranked = get_intraday_rank(intraday, universe, windows, str(signal.get("bar_frequency", "30m")))
    gate = broad_market_gate(index_frame, gate_window=gate_window)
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
    ranked = _top_deterministic(
        ranked[ranked["score_raw"] > 0], max(1, int(signal.get("top_n", 1)))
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
    sort_cols = [
        col
        for col in ("trade_date", "bar_time", "timestamp", "datetime", "known_at")
        if col in current.columns
    ]
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = current.loc[current["security_code"].astype(str).eq(code)]
        if sort_cols:
            sub = sub.sort_values(sort_cols, kind="mergesort")
        values = (
            pd.to_numeric(sub.get("close", pd.Series(dtype=float)), errors="coerce")
            .dropna()
            .astype(float)
            .tail(required)
        )
        if len(values) < required:
            continue
        arr = values.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        series = pd.Series(arr)
        bbi = float(np.mean([series.rolling(window).mean().iloc[-1] for window in windows]))
        if not np.isfinite(bbi) or bbi <= 0:
            continue
        score = float(arr[-1] / bbi - 1.0)
        if not np.isfinite(score):
            continue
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


def broad_market_gate(frame: pd.DataFrame, *, gate_window: int = 20) -> dict[str, object]:
    if not {"trade_date", "security_code", "close"}.issubset(frame.columns):
        raise ValueError("index_market_daily requires trade_date, security_code and close")
    if gate_window < 2:
        raise ValueError("gate_window must be at least 2")
    ordered = frame.sort_values("trade_date", kind="mergesort")
    returns: list[float] = []
    for _, group in ordered.groupby("security_code", sort=True):
        closes = (
            pd.to_numeric(group["close"], errors="coerce")
            .dropna()
            .astype(float)
            .tail(gate_window)
            .to_numpy(dtype=float)
        )
        if len(closes) < 2 or not np.all(np.isfinite(closes)) or closes[0] <= 0 or closes[-1] <= 0:
            continue
        ret = float(closes[-1] / closes[0] - 1.0)
        if np.isfinite(ret):
            returns.append(ret)
    best = float(max(returns)) if returns else float("nan")
    return {"risk_on": bool(np.isfinite(best) and best > 0), "market_best_return": best}


def get_rank(
    prices: pd.DataFrame, universe: pd.DataFrame, windows: tuple[int, ...]
) -> pd.DataFrame:
    if not windows or min(windows) < 1:
        raise ValueError("BBI windows must be positive")
    rows: list[dict[str, object]] = []
    required_sessions = max(windows)
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = (
            pd.to_numeric(sub["close"], errors="coerce")
            .dropna()
            .astype(float)
            .tail(required_sessions)
        )
        if len(values) < required_sessions:
            continue
        arr = values.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        series = pd.Series(arr)
        bbi = float(np.mean([series.rolling(window).mean().iloc[-1] for window in windows]))
        if not np.isfinite(bbi) or bbi <= 0:
            continue
        score = float(arr[-1] / bbi - 1.0)
        if not np.isfinite(score):
            continue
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
