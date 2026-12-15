"""ETF momentum with a trend-gate overlay."""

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
    if signal.get("implementation") == "jk2bt_rsrs_v1":
        return generate_jk2bt_intent(request)
    lookback = int(signal.get("lookback_days", signal.get("window", 20)))
    top_n = max(1, int(signal.get("top_n", 3)))
    min_slope = float(signal.get("min_rsrs_slope", 0.0))
    neutral_multiplier = float(signal.get("neutral_multiplier", 0.0))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_rank(prices, universe, lookback, min_slope, neutral_multiplier)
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
        rebalance_reason="gate",
        cash_target_weight=cash_w,
    )


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Implement the source RSRS gate and the MA90-bias momentum rank.

    The reference index is a separate logical dataset.  It is intentionally
    not approximated with an ETF close: if the dataset is absent, the source
    profile is data-blocked instead of silently changing the gate semantics.
    """
    signal = request.runtime.signal_config
    try:
        index_frame = request.data.dataset("index_market_daily")
    except KeyError:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("INDEX_MARKET_DATA_REQUIRED",),
        )
    reference = str(signal.get("reference_security", "000300.XSHG"))
    index_frame = index_frame.loc[index_frame["security_code"].astype(str).eq(reference)].copy()
    required = int(signal.get("rsrs_window", 18)) + int(signal.get("rsrs_zscore_window", 1100))
    if len(index_frame) < required:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=index_frame,
            status="NO_SIGNAL",
            reason_codes=("INDEX_HISTORY_INSUFFICIENT",),
        )
    rsrs = rsrs_gate(
        index_frame,
        window=int(signal.get("rsrs_window", 18)),
        zscore_window=int(signal.get("rsrs_zscore_window", 1100)),
        threshold=float(signal.get("rsrs_threshold", 0.7)),
    )
    if not rsrs["risk_on"]:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame([rsrs]),
            rebalance_reason="jk2bt_rsrs_gate",
            status="NO_SIGNAL",
            reason_codes=("RSRS_RISK_OFF",),
        )
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_jk2bt_rank(
        prices,
        universe,
        momentum_days=int(signal.get("momentum_days", 10)),
        bias_window=int(signal.get("bias_window", 90)),
    )
    if not ranked.empty:
        ranked = ranked.nlargest(max(1, int(signal.get("top_n", 1))), "score_raw")
        ranked["gate_state"] = "RISK_ON"
        ranked["rsrs_score"] = float(rsrs["rsrs_score"])
        ranked["rsrs_slope"] = float(rsrs["slope"])
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="jk2bt_rsrs_rank",
    )


def rsrs_gate(
    index_frame: pd.DataFrame,
    *,
    window: int,
    zscore_window: int,
    threshold: float,
) -> dict[str, float | bool]:
    if not {"high", "low", "close"}.issubset(index_frame.columns):
        raise ValueError("index_market_daily requires high, low and close for RSRS")
    ordered = (
        index_frame.sort_values("trade_date")
        .drop_duplicates(subset=["trade_date"], keep="last")
        .dropna(subset=["high", "low", "close"])
    )
    if len(ordered) < window:
        return {"risk_on": False, "slope": float("nan"), "r2": 0.0, "rsrs_score": float("nan")}
    highs = ordered["high"].to_numpy(dtype=float)
    lows = ordered["low"].to_numpy(dtype=float)
    slopes: list[float] = []
    for end in range(window, len(ordered) + 1):
        lw = lows[end - window : end]
        hw = highs[end - window : end]
        if not (np.all(np.isfinite(lw)) and np.all(np.isfinite(hw))) or float(np.ptp(lw)) <= 0.0:
            slopes.append(float("nan"))
        else:
            slopes.append(float(np.polyfit(lw, hw, 1)[0]))
    latest_slopes_all = np.asarray(slopes[-zscore_window:], dtype=float)
    latest_slopes = latest_slopes_all[np.isfinite(latest_slopes_all)]
    if latest_slopes.size == 0 or not np.isfinite(latest_slopes_all[-1]):
        return {"risk_on": False, "slope": float("nan"), "r2": 0.0, "rsrs_score": float("nan")}
    std = float(np.std(latest_slopes))
    zscore = (float(latest_slopes_all[-1]) - float(np.mean(latest_slopes))) / std if std > 0 else 0.0
    latest_low = lows[-window:]
    latest_high = highs[-window:]
    if float(np.ptp(latest_low)) <= 0.0:
        r2 = 0.0
    else:
        _, _, r2 = ols_stats(latest_low, latest_high)
    rsrs_score = zscore * r2
    close = ordered["close"].to_numpy(dtype=float)
    ma60 = float(np.mean(close[-60:])) if len(close) >= 60 else float("nan")
    risk_on = bool(rsrs_score > threshold and np.isfinite(ma60) and close[-1] >= ma60)
    return {
        "risk_on": risk_on,
        "slope": float(slopes[-1]),
        "r2": float(r2),
        "rsrs_score": float(rsrs_score),
    }


def ols_stats(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    slope, intercept = np.polyfit(x, y, 1)
    fitted = slope * x + intercept
    total = float(np.sum((y - y.mean()) ** 2))
    r2 = 1.0 - float(np.sum((y - fitted) ** 2)) / total if total > 0 else 0.0
    return float(intercept), float(slope), float(max(0.0, r2))


def get_jk2bt_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    *,
    momentum_days: int,
    bias_window: int,
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            prices.loc[prices["security_code"].astype(str).eq(code), "close"].dropna().astype(float)
        )
        if len(values) < bias_window + momentum_days:
            continue
        ma = values.rolling(bias_window).mean()
        bias = (values / ma).replace([np.inf, -np.inf], np.nan).dropna().tail(momentum_days).to_numpy()
        if len(bias) < 2 or not np.isfinite(bias[0]) or bias[0] <= 0:
            continue
        score = float(np.polyfit(np.arange(len(bias)), bias / bias[0], 1)[0])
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


def get_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
    min_slope: float,
    neutral_multiplier: float,
) -> pd.DataFrame:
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
        arr = values.to_numpy(dtype=float)
        if not np.all(np.isfinite(arr)) or (arr <= 0).any():
            continue
        slope = float(np.polyfit(np.arange(len(arr), dtype=float), np.log(arr), 1)[0])
        r2 = linear_r2(arr)
        gate_state = "RISK_ON" if slope >= min_slope else "NEUTRAL"
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(arr[-1] / arr[0] - 1.0) * max(r2, 0.0),
                "gate_state": gate_state,
                "exposure_multiplier": 1.0 if gate_state == "RISK_ON" else neutral_multiplier,
                "rsrs_slope": slope,
            }
        )
    return pd.DataFrame(rows)


def linear_r2(values: np.ndarray) -> float:
    if len(values) < 2 or (values <= 0).any():
        return 0.0
    x = np.arange(len(values), dtype=float)
    y = np.log(values.astype(float))
    slope, intercept = np.polyfit(x, y, 1)
    fitted = slope * x + intercept
    total = float(np.sum((y - y.mean()) ** 2))
    return float(max(0.0, 1.0 - np.sum((y - fitted) ** 2) / total)) if total > 0 else 0.0
