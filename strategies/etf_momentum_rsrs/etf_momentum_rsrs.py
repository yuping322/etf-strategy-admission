"""ETF momentum with a trend-gate overlay."""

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


def _safe_ols(x: np.ndarray, y: np.ndarray) -> tuple[float, float] | None:
    """Closed-form 1D OLS (slope, intercept) immune to zero-variance and SVD failures."""
    if len(x) < 2 or len(x) != len(y):
        return None
    if not (np.all(np.isfinite(x)) and np.all(np.isfinite(y))):
        return None
    x_mean = float(np.mean(x))
    y_mean = float(np.mean(y))
    dx = x - x_mean
    denom = float(np.dot(dx, dx))
    if not np.isfinite(denom) or denom <= 1e-15:
        return 0.0, y_mean
    slope = float(np.dot(dx, y - y_mean) / denom)
    intercept = float(y_mean - slope * x_mean)
    if not (np.isfinite(slope) and np.isfinite(intercept)):
        return None
    return slope, intercept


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
    if signal.get("implementation") == "jk2bt_rsrs_v1":
        return generate_jk2bt_intent(request)
    lookback = int(signal.get("lookback_days", signal.get("window", 20)))
    top_n = max(1, int(signal.get("top_n", 3)))
    min_slope = float(signal.get("min_rsrs_slope", 0.0))
    neutral_multiplier = float(signal.get("neutral_multiplier", 0.0))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_rank(prices, universe, lookback, min_slope, neutral_multiplier)
    if not ranked.empty:
        ranked = _top_deterministic(ranked[ranked["score_raw"] > 0], top_n)
    return make_target_portfolio(request, ranked, observations=ranked, rebalance_reason="gate")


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
    aliases = _code_aliases(reference)
    index_frame = index_frame.loc[
        index_frame["security_code"].astype(str).str.strip().str.upper().isin(aliases)
    ].copy()
    window = max(2, int(signal.get("rsrs_window", 18)))
    zscore_window = max(2, int(signal.get("rsrs_zscore_window", 1100)))
    required = window + zscore_window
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
        window=window,
        zscore_window=zscore_window,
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
        ranked = _top_deterministic(ranked, max(1, int(signal.get("top_n", 1))))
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
    if window < 2 or zscore_window < 1:
        raise ValueError("RSRS window must be >= 2 and zscore_window >= 1")
    ordered = index_frame.sort_values("trade_date", kind="mergesort")
    if not {"high", "low", "close"}.issubset(ordered.columns):
        raise ValueError("index_market_daily requires high, low and close for RSRS")
    # Truncate to the exact required trailing horizon to avoid O(T^2) degradation.
    needed = max(window + zscore_window - 1, 60)
    ordered = ordered.tail(needed)
    highs = pd.to_numeric(ordered["high"], errors="coerce").to_numpy(dtype=float)
    lows = pd.to_numeric(ordered["low"], errors="coerce").to_numpy(dtype=float)
    close = pd.to_numeric(ordered["close"], errors="coerce").to_numpy(dtype=float)
    if len(ordered) < window:
        return {"risk_on": False, "slope": 0.0, "r2": 0.0, "rsrs_score": 0.0}

    slopes: list[float] = []
    start_end = max(window, len(ordered) - zscore_window + 1)
    for end in range(start_end, len(ordered) + 1):
        fit = _safe_ols(lows[end - window : end], highs[end - window : end])
        if fit is not None:
            slopes.append(fit[0])
    if not slopes:
        return {"risk_on": False, "slope": 0.0, "r2": 0.0, "rsrs_score": 0.0}
    latest_slopes = np.asarray(slopes[-zscore_window:], dtype=float)
    std = float(np.std(latest_slopes))
    zscore = (
        (latest_slopes[-1] - float(np.mean(latest_slopes))) / std
        if np.isfinite(std) and std > 1e-15
        else 0.0
    )
    latest_low = lows[-window:]
    latest_high = highs[-window:]
    _, latest_slope, r2 = ols_stats(latest_low, latest_high)
    rsrs_score = float(zscore * r2)
    if len(close) >= 60 and np.all(np.isfinite(close[-60:])):
        ma60 = float(np.mean(close[-60:]))
    else:
        ma60 = float("nan")
    latest_close = float(close[-1]) if len(close) > 0 else float("nan")
    risk_on = bool(
        np.isfinite(rsrs_score)
        and np.isfinite(ma60)
        and np.isfinite(latest_close)
        and latest_close > 0
        and rsrs_score > threshold
        and latest_close >= ma60
    )
    return {
        "risk_on": risk_on,
        "slope": float(latest_slope),
        "r2": float(r2),
        "rsrs_score": float(rsrs_score) if np.isfinite(rsrs_score) else 0.0,
    }


def ols_stats(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    x_arr = np.asarray(x, dtype=float)
    y_arr = np.asarray(y, dtype=float)
    fit = _safe_ols(x_arr, y_arr)
    if fit is None:
        return 0.0, 0.0, 0.0
    slope, intercept = fit
    fitted = slope * x_arr + intercept
    total = float(np.sum((y_arr - y_arr.mean()) ** 2))
    r2 = 1.0 - float(np.sum((y_arr - fitted) ** 2)) / total if total > 1e-15 else 0.0
    if not np.isfinite(r2):
        r2 = 0.0
    return float(intercept), float(slope), float(max(0.0, min(1.0, r2)))


def get_jk2bt_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    *,
    momentum_days: int,
    bias_window: int,
) -> pd.DataFrame:
    if momentum_days < 2 or bias_window < 1:
        return pd.DataFrame()
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)
        if len(values) < bias_window + momentum_days:
            continue
        arr = values.tail(bias_window + momentum_days).to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        series = pd.Series(arr)
        ma = series.rolling(bias_window).mean()
        bias = (
            (series / ma)
            .replace([np.inf, -np.inf], np.nan)
            .dropna()
            .tail(momentum_days)
            .to_numpy(dtype=float)
        )
        if len(bias) < 2 or not np.all(np.isfinite(bias)) or bias[0] <= 0:
            continue
        fit = _safe_ols(np.arange(len(bias), dtype=float), bias / bias[0])
        if fit is None or not np.isfinite(fit[0]):
            continue
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(fit[0]),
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
        fit = _safe_ols(np.arange(len(arr), dtype=float), np.log(arr))
        if fit is None:
            continue
        slope = float(fit[0])
        r2 = linear_r2(arr)
        score = float(arr[-1] / arr[0] - 1.0) * max(r2, 0.0)
        if not np.isfinite(score):
            continue
        gate_state = "RISK_ON" if slope >= min_slope else "NEUTRAL"
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": score,
                "gate_state": gate_state,
                "exposure_multiplier": 1.0 if gate_state == "RISK_ON" else neutral_multiplier,
                "rsrs_slope": slope,
            }
        )
    return pd.DataFrame(rows)


def linear_r2(values: np.ndarray) -> float:
    arr = np.asarray(values, dtype=float)
    if len(arr) < 2 or not np.all(np.isfinite(arr)) or (arr <= 0).any():
        return 0.0
    x = np.arange(len(arr), dtype=float)
    y = np.log(arr)
    fit = _safe_ols(x, y)
    if fit is None:
        return 0.0
    slope, intercept = fit
    fitted = slope * x + intercept
    total = float(np.sum((y - y.mean()) ** 2))
    if total <= 1e-15 or not np.isfinite(total):
        return 0.0
    r2 = 1.0 - float(np.sum((y - fitted) ** 2)) / total
    return float(max(0.0, min(1.0, r2))) if np.isfinite(r2) else 0.0
