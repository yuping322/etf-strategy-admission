"""USD/CNY 60-day trend-reversal macro-gated ETF momentum rotation (analysis_v2 D8Usd port).

Consumes the PIT-lagged ``macro_fx_usdcny`` logical dataset (``trade_date``, ``usdcny``),
computes the 60-day inverted USD/CNY return (RMB strengthening = risk-on) standardized
into a rolling z-score, and gates monthly Top-N ETF momentum with optional defensive
bond/money-market ETF parking when risk-off. Fails closed (``DATA_BLOCKED``) when the
macro FX dataset is absent, and returns ``NO_REBALANCE`` when stale beyond
``max_fx_staleness_days``.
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
    """Gate monthly ETF momentum rotation with a lagged USD/CNY trend-reversal z-score."""
    signal = request.runtime.signal_config
    mom_window = max(5, int(signal.get("momentum_window", 20)))
    fx_trend_window = max(10, int(signal.get("fx_trend_window", 60)))
    fx_zscore_window = max(20, int(signal.get("fx_zscore_window", 252)))
    fx_zscore_min_periods = max(20, int(signal.get("fx_zscore_min_periods", 60)))
    zscore_threshold = float(signal.get("zscore_threshold", 0.5))
    fx_lag = max(1, int(signal.get("fx_lag_sessions", 1)))
    max_staleness_days = max(1, int(signal.get("max_fx_staleness_days", 15)))
    top_n = max(1, int(signal.get("top_n", 3)))
    defensive_code = str(signal.get("defensive_parking_code", "511010.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 1.0))
    )

    universe = request.data.universe()
    if universe.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("EMPTY_UNIVERSE",),
        )

    try:
        fx_df = request.data.dataset("macro_fx_usdcny")
    except KeyError:
        fx_df = pd.DataFrame()
    if fx_df.empty or not {"trade_date", "usdcny"}.issubset(fx_df.columns):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("MACRO_FX_USDCNY_UNAVAILABLE",),
        )

    as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()
    fdf = fx_df.copy()
    fdf["trade_date"] = pd.to_datetime(fdf["trade_date"])
    fdf = fdf.loc[fdf["trade_date"].dt.normalize() <= as_of_ts]
    fdf = fdf.sort_values("trade_date").drop_duplicates(subset=["trade_date"], keep="last")
    fdf["usdcny"] = (
        pd.to_numeric(fdf["usdcny"], errors="coerce").replace([np.inf, -np.inf], np.nan)
    )
    fdf = fdf.dropna(subset=["usdcny"])
    fdf = fdf.loc[fdf["usdcny"] > 0.0]

    if fdf.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_FX_HISTORY",),
        )

    last_dt = pd.Timestamp(fdf["trade_date"].iloc[-1]).normalize()
    eff_drop = fx_lag if last_dt == as_of_ts else max(0, fx_lag - 1)
    min_needed = fx_trend_window + fx_zscore_min_periods + eff_drop
    if len(fdf) < min_needed:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_FX_HISTORY",),
        )

    lagged = fdf.iloc[:-eff_drop] if eff_drop > 0 else fdf
    latest_fx_dt = pd.Timestamp(lagged["trade_date"].iloc[-1]).normalize()
    if int((as_of_ts - latest_fx_dt).days) > max_staleness_days:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("STALE_MACRO_FX_USDCNY",),
        )

    series = lagged["usdcny"].astype(float)
    # Inverted 60d USD/CNY return: positive when USD weakens / RMB strengthens.
    inv_ret = -(series / series.shift(fx_trend_window) - 1.0)
    inv_ret = inv_ret.replace([np.inf, -np.inf], np.nan).dropna()
    if len(inv_ret) < fx_zscore_min_periods:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_FX_HISTORY",),
        )

    tail = inv_ret.tail(fx_zscore_window).to_numpy(dtype=float)
    std = float(np.std(tail, ddof=1))
    mean = float(np.mean(tail))
    zscore = float((tail[-1] - mean) / std) if np.isfinite(std) and std > 1e-12 else 0.0
    risk_on = bool(np.isfinite(zscore) and zscore > zscore_threshold)

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    obs_meta = {
        "usdcny_latest": float(series.iloc[-1]),
        "fx_inv_ret_60d": float(tail[-1]),
        "fx_zscore": zscore,
        "gate_state": "RISK_ON" if risk_on else "RISK_OFF",
    }

    if not risk_on:
        if defensive_code and defensive_code in meta_by_code:
            px_def = request.data.history([defensive_code], fields=["close"])
            valid_def = (
                not px_def.empty
                and pd.to_numeric(px_def["close"], errors="coerce").dropna().gt(0).any()
            )
            if valid_def:
                meta = meta_by_code[defensive_code]
                w = min(1.0, max_single)
                target = pd.DataFrame(
                    [
                        {
                            "security_code": defensive_code,
                            "sleeve": str(meta["sleeve"]),
                            "tracking_index_id": str(meta["tracking_index_id"]),
                            "clone_group_id": str(meta["clone_group_id"]),
                            "score_raw": 1.0,
                            "target_weight": w,
                            **obs_meta,
                        }
                    ]
                )
                cash_target = max(0.0, 1.0 - w) if w < 1.0 - 1e-12 else None
                return make_target_portfolio(
                    request,
                    target,
                    observations=target,
                    status="READY",
                    rebalance_reason="usd_trend_risk_off_defensive_park",
                    cash_target_weight=cash_target,
                )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame([{"security_code": sorted(meta_by_code)[0], **obs_meta}]),
            status="NO_SIGNAL",
            rebalance_reason="usd_trend_risk_off_cash",
            reason_codes=("USD_TREND_RISK_OFF",),
        )

    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    rows: list[dict[str, object]] = []
    need_bars = mom_window + 1
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        closes = pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)
        if len(closes) < need_bars:
            continue
        c0 = float(closes.iloc[-need_bars])
        c1 = float(closes.iloc[-1])
        if not (np.isfinite(c0) and np.isfinite(c1) and c0 > 0.0 and c1 > 0.0):
            continue
        rows.append(
            {
                "security_code": code,
                "sleeve": str(meta["sleeve"]),
                "tracking_index_id": str(meta["tracking_index_id"]),
                "clone_group_id": str(meta["clone_group_id"]),
                "score_raw": float(c1 / c0 - 1.0),
                **obs_meta,
            }
        )

    if not rows:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_VALID_CANDIDATES",),
        )

    obs = pd.DataFrame(rows)
    selected = (
        obs.sort_values(["score_raw", "security_code"], ascending=[False, True])
        .head(top_n)
        .copy()
    )
    w = min(1.0 / len(selected), max_single)
    selected["target_weight"] = float(w)
    invested = float(selected["target_weight"].sum())
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        selected,
        observations=obs,
        status="READY",
        rebalance_reason="usd_trend_risk_on_momentum",
        cash_target_weight=cash_target,
    )
