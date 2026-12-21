"""ETF NAV discount selection with explicit lagged-NAV semantics."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    if signal.get("implementation") == "jk2bt_premium_discount_v1":
        return generate_jk2bt_intent(request)
    return _build(request, signal)


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Implement the source's liquid, deeply discounted ETF selection rule."""
    return _build(request, request.runtime.signal_config, source_mode=True)


def _build(
    request: StrategyRequest,
    signal: dict[str, Any],
    *,
    source_mode: bool = False,
) -> IntentBuildResult:
    top_n = max(1, int(signal.get("top_n", 2)))
    nav_lag = max(1, int(signal.get("nav_lag_sessions", 1)))
    nav_field = str(signal.get("nav_field", "nav"))
    threshold = float(signal.get("premium_threshold", -0.005))
    threshold_floor = float(signal.get("adaptive_threshold_floor", threshold))
    step = float(signal.get("adaptive_threshold_step", 0.0))
    max_abs = float(signal.get("max_abs_premium", 0.20))
    min_amount = float(signal.get("min_amount_cny", 0.0))
    universe = request.data.universe()
    codes = universe["security_code"].astype(str).tolist()
    prices = request.data.history(codes, fields=["close", "amount"], price_mode="raw")
    try:
        nav = request.data.dataset("etf_nav_iopv")
    except KeyError:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("NAV_IOPV_UNAVAILABLE",),
        )
    if nav.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("NAV_IOPV_UNAVAILABLE",),
        )
    if nav_field not in nav.columns:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=(f"NAV_FIELD_MISSING:{nav_field}",),
        )
    rows = rank_discount(
        prices,
        nav,
        universe,
        nav_lag=nav_lag,
        max_abs_premium=max_abs,
        nav_field=nav_field,
    )
    if rows.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=rows,
            status="NO_SIGNAL",
            reason_codes=("NO_VALID_NAV_DISCOUNT",),
        )
    if min_amount > 0:
        rows = rows.loc[pd.to_numeric(rows["amount"], errors="coerce") >= min_amount].copy()
    if rows.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=rows,
            status="NO_SIGNAL",
            reason_codes=("LIQUIDITY_FILTER_EMPTY",),
        )
    selected = rows.loc[rows["premium"] <= threshold].copy()
    adaptive_threshold = threshold
    if source_mode and selected.empty and step > 0:
        adaptive_threshold = threshold
        while selected.empty and adaptive_threshold < threshold_floor - 1e-12:
            adaptive_threshold = min(adaptive_threshold + step, threshold_floor)
            selected = rows.loc[rows["premium"] <= adaptive_threshold].copy()
    selected = (
        selected.sort_values(["premium", "security_code"], ascending=[True, True])
        .head(top_n)
        .copy()
    )
    max_single = request.runtime.max_single_etf_weight
    if max_single is not None:
        required_count = int(np.ceil(1.0 / float(max_single) - 1e-12))
        if len(selected) < required_count:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=rows.assign(adaptive_threshold=adaptive_threshold),
                status="NO_SIGNAL",
                reason_codes=("INSUFFICIENT_WEIGHT_CAPACITY",),
            )
    selected["score_raw"] = -selected["premium"]
    warnings = (f"adaptive_threshold={adaptive_threshold:.6f}",) if source_mode else ()
    return make_target_portfolio(
        request,
        selected,
        observations=rows.assign(adaptive_threshold=adaptive_threshold),
        rebalance_reason="jk2bt_premium_discount" if source_mode else "premium_discount",
        warnings=warnings,
    )


def rank_discount(
    prices: pd.DataFrame,
    nav: pd.DataFrame,
    universe: pd.DataFrame,
    *,
    nav_lag: int,
    max_abs_premium: float,
    nav_field: str = "nav",
) -> pd.DataFrame:
    """Return one latest, PIT-safe close / lagged NAV observation per ETF."""
    if nav_lag < 1:
        raise ValueError("nav_lag must be positive")
    price = prices.copy()
    nav_frame = nav.copy()
    for frame in (price, nav_frame):
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        frame["security_code"] = frame["security_code"].astype(str)
    price["close"] = pd.to_numeric(price["close"], errors="coerce")
    if "amount" in price.columns:
        price["amount"] = pd.to_numeric(price["amount"], errors="coerce")
    else:
        price["amount"] = np.nan
    price = price.sort_values(["security_code", "trade_date"], kind="mergesort").drop_duplicates(
        subset=["security_code", "trade_date"], keep="last"
    )
    nav_frame = nav_frame.sort_values(
        ["security_code", "trade_date"], kind="mergesort"
    ).drop_duplicates(subset=["security_code", "trade_date"], keep="last")
    if nav_field not in nav_frame.columns:
        raise KeyError(f"NAV/IOPV dataset missing configured field: {nav_field}")
    nav_frame[nav_field] = pd.to_numeric(nav_frame[nav_field], errors="coerce")
    nav_frame["known_nav"] = nav_frame.groupby("security_code")[nav_field].shift(nav_lag)
    latest_price = price.groupby("security_code", as_index=False).tail(1)
    latest_nav = nav_frame.groupby("security_code", as_index=False).tail(1)
    merged = latest_price.merge(
        latest_nav[["security_code", "known_nav"]], on="security_code", how="inner"
    )
    merged = merged.loc[
        np.isfinite(merged["close"])
        & (merged["close"] > 0)
        & np.isfinite(merged["known_nav"])
        & (merged["known_nav"] > 0)
    ].copy()
    merged["premium"] = merged["close"] / merged["known_nav"] - 1.0
    merged = merged.replace([np.inf, -np.inf], np.nan).dropna(subset=["premium"])
    merged = merged.loc[merged["premium"].abs() <= max_abs_premium]
    meta = universe[["security_code", "sleeve", "tracking_index_id", "clone_group_id"]].copy()
    meta["security_code"] = meta["security_code"].astype(str)
    merged = merged.merge(meta, on="security_code", how="inner", validate="one_to_one")
    merged["score_raw"] = -merged["premium"]
    return merged[
        [
            "security_code",
            "sleeve",
            "tracking_index_id",
            "clone_group_id",
            "score_raw",
            "premium",
            "known_nav",
            "close",
            "amount",
        ]
    ].sort_values(["premium", "security_code"], ascending=[True, True])


__all__ = ["generate_intent", "generate_jk2bt_intent", "rank_discount"]
