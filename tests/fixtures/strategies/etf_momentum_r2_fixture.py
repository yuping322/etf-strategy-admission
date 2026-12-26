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

_EXP_CLIP_MIN = -50.0
_EXP_CLIP_MAX = 50.0


def _parse_strict_bool(value: object, *, default: bool = True, field_name: str = "flag") -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, np.integer)) and int(value) in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise ValueError(f"invalid boolean value for {field_name}: {value!r}")


def _safe_wls(
    x: np.ndarray,
    y: np.ndarray,
    weights: np.ndarray | None = None,
) -> tuple[float, float, float] | None:
    """Closed-form 1D OLS/WLS returning (slope, intercept, r2) without SVD crashes."""
    if len(x) < 2 or len(x) != len(y):
        return None
    if not (np.all(np.isfinite(x)) and np.all(np.isfinite(y))):
        return None
    if weights is None:
        w = np.ones(len(x), dtype=float)
    else:
        w = np.asarray(weights, dtype=float)
        if len(w) != len(x) or not np.all(np.isfinite(w)) or (w < 0).any():
            return None
    w_sum = float(np.sum(w))
    if not isfinite(w_sum) or w_sum <= 1e-15:
        return None
    x_bar = float(np.sum(w * x) / w_sum)
    y_bar = float(np.sum(w * y) / w_sum)
    dx = x - x_bar
    dy = y - y_bar
    s_xx = float(np.sum(w * dx * dx))
    if not isfinite(s_xx) or s_xx <= 1e-15:
        return 0.0, y_bar, 0.0
    slope = float(np.sum(w * dx * dy) / s_xx)
    intercept = float(y_bar - slope * x_bar)
    if not (isfinite(slope) and isfinite(intercept)):
        return None
    y_hat = slope * x + intercept
    ss_res = float(np.sum(w * (y - y_hat) ** 2))
    ss_tot = float(np.sum(w * dy * dy))
    r2 = 0.0 if ss_tot <= 1e-15 else max(0.0, min(1.0, 1.0 - ss_res / ss_tot))
    if not isfinite(r2):
        r2 = 0.0
    return slope, intercept, float(r2)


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
    if signal.get("implementation") == "wls_r2_v1":
        return generate_wls_intent(request)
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
        ranked = _top_deterministic(ranked[ranked["score_raw"] > 0], top_n)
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
        ranked = _top_deterministic(ranked[ranked["score_raw"] > 0], top_n)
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
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = pd.to_numeric(sub["close"], errors="coerce").dropna().tail(lookback).astype(float)
        if len(values) < lookback:
            continue
        arr = values.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        log_values = np.log(arr)
        fit = _safe_wls(x, log_values)
        if fit is None:
            continue
        slope, _, r2 = fit
        exponent = float(np.clip(slope * annualization_sessions, _EXP_CLIP_MIN, _EXP_CLIP_MAX))
        annualized_return = float(np.expm1(exponent))
        score = annualized_return * r2
        if isfinite(score):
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
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = pd.to_numeric(sub["close"], errors="coerce").dropna().tail(lookback)
        if len(values) < lookback:
            continue
        window = values.astype(float).to_numpy()
        if (window <= 0).any() or not np.all(np.isfinite(window)):
            continue
        x = np.arange(lookback, dtype=float)
        log_y = np.log(window)
        fit = _safe_wls(x, log_y)
        if fit is None:
            continue
        _, _, r2 = fit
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


def generate_wls_intent(request: StrategyRequest) -> IntentBuildResult:
    """Linear-weighted WLS log-price R² momentum with explicit cash-clear on all-negative scores."""
    signal = request.runtime.signal_config
    lookback = max(5, int(signal.get("lookback_days", 25)))
    top_n = max(1, int(signal.get("top_n", 1)))
    annualization = float(signal.get("annualization_sessions", 250.0))
    weight_start = float(signal.get("weight_start", 1.0))
    weight_end = float(signal.get("weight_end", 2.0))
    min_score = float(signal.get("min_score", 0.0))
    switch_buffer_ratio = float(signal.get("switch_buffer_ratio", 0.0))
    skip_if_same = _parse_strict_bool(
        signal.get("skip_if_same_holding", True),
        default=True,
        field_name="skip_if_same_holding",
    )

    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked_all = get_wls_rank(
        prices,
        universe,
        lookback=lookback,
        annualization_sessions=annualization,
        weight_start=weight_start,
        weight_end=weight_end,
    )
    if ranked_all.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_WLS_HISTORY",),
        )

    positive = _top_deterministic(ranked_all.loc[ranked_all["score_raw"] > min_score], top_n)
    p_state = request.portfolio_state
    held_codes = (
        sorted(code for code, pos in p_state.positions.items() if pos.shares > 0)
        if p_state is not None and p_state.positions
        else []
    )
    if positive.empty:
        if not held_codes:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=ranked_all,
                status="NO_REBALANCE",
                reason_codes=("ALL_SCORES_BELOW_THRESHOLD_ALREADY_CASH",),
            )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=ranked_all,
            status="READY",
            cash_target_weight=1.0,
            rebalance_reason="wls_r2_clear_to_cash",
            reason_codes=("ALL_SCORES_BELOW_THRESHOLD",),
        )

    selected_codes = sorted(positive["security_code"].astype(str).tolist())
    if skip_if_same and top_n == 1 and held_codes == selected_codes:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=ranked_all,
            status="NO_REBALANCE",
            reason_codes=("SAME_TOP1_HOLDING",),
        )
    if switch_buffer_ratio > 0.0 and top_n == 1 and len(held_codes) == 1:
        held_code = held_codes[0]
        held_rows = ranked_all.loc[ranked_all["security_code"].astype(str).eq(held_code)]
        if not held_rows.empty:
            held_score = float(held_rows.iloc[0]["score_raw"])
            top_score = float(positive.iloc[0]["score_raw"])
            if held_score > min_score:
                threshold_score = (
                    held_score * (1.0 + switch_buffer_ratio)
                    if held_score >= 0.0
                    else held_score * (1.0 - switch_buffer_ratio)
                )
                if top_score < threshold_score:
                    return make_target_portfolio(
                        request,
                        pd.DataFrame(),
                        observations=ranked_all,
                        status="NO_REBALANCE",
                        reason_codes=("SWITCH_BUFFER_NOT_MET",),
                    )

    return make_target_portfolio(
        request,
        positive.copy(),
        observations=ranked_all,
        rebalance_reason="wls_r2_rank",
    )


def get_wls_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    *,
    lookback: int,
    annualization_sessions: float,
    weight_start: float = 1.0,
    weight_end: float = 2.0,
) -> pd.DataFrame:
    if lookback < 5 or annualization_sessions <= 0:
        raise ValueError("WLS R2 parameters are invalid")
    rows: list[dict[str, object]] = []
    x = np.arange(lookback, dtype=float)
    w = np.linspace(weight_start, weight_end, lookback, dtype=float)
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = pd.to_numeric(sub["close"], errors="coerce").dropna().tail(lookback).astype(float)
        if len(values) < lookback:
            continue
        arr = values.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        log_y = np.log(arr)
        fit = _safe_wls(x, log_y, weights=w)
        if fit is None:
            continue
        slope, _, r2 = fit
        exponent = float(np.clip(slope * annualization_sessions, _EXP_CLIP_MIN, _EXP_CLIP_MAX))
        annualized_return = float(np.expm1(exponent))
        score = annualized_return * r2
        if isfinite(score):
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
