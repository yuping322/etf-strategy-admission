"""ETF industry/group rotation."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _code_aliases(code: str) -> set[str]:
    clean = str(code).strip().upper()
    aliases = {clean}
    if clean.endswith(".XSHG"):
        aliases.add(clean[:-5] + ".SH")
    elif clean.endswith(".SH"):
        aliases.add(clean[:-3] + ".XSHG")
    elif clean.endswith(".XSHE"):
        aliases.add(clean[:-5] + ".SZ")
    elif clean.endswith(".SZ"):
        aliases.add(clean[:-3] + ".XSHE")
    return aliases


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
    gate_window = max(2, int(signal.get("market_gate_window", 20)))
    ranked = get_intraday_group_rank(
        intraday,
        universe,
        windows,
        str(signal.get("bar_frequency", "30m")),
    )
    gate = broad_market_gate(index_frame, gate_window=gate_window)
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
        defensive = str(signal.get("defensive_asset", "")).strip()
        aliases = _code_aliases(defensive) if defensive else set()
        fallback = ranked.loc[
            ranked["security_code"].astype(str).str.strip().str.upper().isin(aliases)
        ].copy()
        if fallback.empty and aliases:
            fallback = universe.loc[
                universe["security_code"].astype(str).str.strip().str.upper().isin(aliases)
            ].copy()
            if not fallback.empty:
                fallback["score_raw"] = 0.0
        if not fallback.empty:
            fallback = fallback.sort_values("security_code", ascending=True).head(1).copy()
            fallback["gate_state"] = "RISK_OFF"
        return make_target_portfolio(
            request,
            fallback,
            observations=ranked,
            rebalance_reason="jk2bt_defensive_fallback",
            status="READY" if not fallback.empty else "NO_SIGNAL",
            reason_codes=() if not fallback.empty else ("DEFENSIVE_ASSET_UNAVAILABLE",),
        )
    group_count = max(1, int(signal.get("group_count", 1)))
    group_scores = (
        ranked.groupby("group", as_index=False)["score_raw"]
        .mean()
        .sort_values(["score_raw", "group"], ascending=[False, True])
        .head(group_count)
    )
    selected = ranked.loc[ranked["group"].isin(group_scores["group"])].copy()
    selected = (
        selected.sort_values(["group", "score_raw", "security_code"], ascending=[True, False, True])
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
                "group": str(meta["tracking_index_id"]),
                "score_raw": score,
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
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
    group_count: int,
) -> pd.DataFrame:
    if lookback < 2:
        return pd.DataFrame()
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = pd.to_numeric(sub["close"], errors="coerce").dropna().tail(lookback)
        if len(values) < lookback:
            continue
        arr = values.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        score = float(arr[-1] / arr[0] - 1.0)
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
    if not rows:
        return pd.DataFrame()
    candidates = pd.DataFrame(rows)
    candidates["group"] = candidates["tracking_index_id"].astype(str)
    group_scores = (
        candidates.groupby("group", as_index=False)["score_raw"]
        .mean()
        .sort_values(["score_raw", "group"], ascending=[False, True])
        .head(group_count)
    )
    return (
        candidates[candidates["group"].isin(group_scores["group"])]
        .sort_values(["group", "score_raw", "security_code"], ascending=[True, False, True])
        .groupby("group", as_index=False)
        .head(1)
    )
