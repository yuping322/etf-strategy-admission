"""#36 Rate Curve Four-Quadrant + Shibor3M Hysteresis Bond Duration Rotation (v2)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    cap_weights_with_cash,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Rotate across 10Y/5Y CGB, short-duration bond, and MMF via curve + Shibor hysteresis."""
    signal = request.runtime.signal_config
    rate_ma_window = max(15, int(signal.get("rate_ma_window", 60)))
    rate_lag = max(1, int(signal.get("rate_lag_sessions", 1)))
    deadband_bps = max(0.0, float(signal.get("deadband_bps", 5.0)))
    min_hold_days = max(0, int(signal.get("min_hold_days", 15)))
    max_staleness_days = max(1, int(signal.get("max_macro_staleness_days", 15)))

    long_bond_code = str(signal.get("long_bond_code", "511260.SH")).strip()
    mid_bond_code = str(signal.get("mid_bond_code", "511010.SH")).strip()
    short_bond_code = str(signal.get("short_bond_code", "511360.SH")).strip()
    cash_code = str(signal.get("cash_code", "511880.SH")).strip()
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
            status="NO_REBALANCE",
            reason_codes=("EMPTY_UNIVERSE",),
        )

    try:
        macro_df = request.data.dataset("macro_bond_yield")
    except KeyError:
        macro_df = pd.DataFrame()
    if macro_df.empty or not {"trade_date", "cn_10y"}.issubset(macro_df.columns):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("MACRO_BOND_YIELD_UNAVAILABLE",),
        )

    as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()
    mdf = macro_df.copy()
    mdf["trade_date"] = pd.to_datetime(mdf["trade_date"])
    mdf = mdf.loc[mdf["trade_date"].dt.normalize() <= as_of_ts]
    mdf = mdf.sort_values("trade_date").drop_duplicates(subset=["trade_date"], keep="last")

    for col in ("cn_10y", "cn_2y", "cn_10y_2y_spread", "shibor_3m"):
        if col in mdf.columns:
            mdf[col] = (
                pd.to_numeric(mdf[col], errors="coerce").replace([np.inf, -np.inf], np.nan).ffill()
            )
    mdf = mdf.dropna(subset=["cn_10y"])
    if mdf.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_RATE_HISTORY",),
        )

    last_dt = pd.Timestamp(mdf["trade_date"].iloc[-1]).normalize()
    eff_drop = rate_lag if last_dt == as_of_ts else max(0, rate_lag - 1)
    if len(mdf) < rate_ma_window + eff_drop:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_RATE_HISTORY",),
        )

    lagged = mdf.iloc[:-eff_drop] if eff_drop > 0 else mdf
    latest_macro_dt = pd.Timestamp(lagged["trade_date"].iloc[-1]).normalize()
    if int((as_of_ts - latest_macro_dt).days) > max_staleness_days:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("STALE_MACRO_BOND_YIELD",),
        )

    # Deadband in percentage points (macro yields are in percent, e.g. 2.50%)
    db = deadband_bps / 100.0
    cn10_now = float(lagged["cn_10y"].iloc[-1])
    cn10_ma = float(lagged["cn_10y"].tail(rate_ma_window).mean())
    rate_diff = cn10_now - cn10_ma

    if (
        "cn_10y_2y_spread" in lagged.columns
        and lagged["cn_10y_2y_spread"].notna().sum() >= rate_ma_window
    ):
        spread_series = lagged["cn_10y_2y_spread"].dropna()
    elif "cn_2y" in lagged.columns and lagged["cn_2y"].notna().sum() >= rate_ma_window:
        spread_series = (lagged["cn_10y"] - lagged["cn_2y"]).dropna()
    else:
        spread_series = pd.Series(dtype=float)

    steepening = False
    if len(spread_series) >= rate_ma_window:
        spread_now = float(spread_series.iloc[-1])
        spread_ma = float(spread_series.tail(rate_ma_window).mean())
        steepening = spread_now > spread_ma + db

    shibor_tight = False
    if "shibor_3m" in lagged.columns and lagged["shibor_3m"].notna().sum() >= rate_ma_window:
        shib = lagged["shibor_3m"].dropna()
        shibor_tight = float(shib.iloc[-1]) > float(shib.tail(rate_ma_window).mean()) + db

    # Optional holding-lock hysteresis when portfolio_state is provided
    prev_state = request.portfolio_state
    if prev_state is not None and min_hold_days > 0:
        last_rebal = getattr(prev_state, "last_rebalance_date", None)
        if last_rebal is not None:
            held_days = int((as_of_ts - pd.Timestamp(last_rebal).normalize()).days)
            if 0 <= held_days < min_hold_days and abs(rate_diff) <= 2.0 * db:
                return make_target_portfolio(
                    request,
                    pd.DataFrame(),
                    observations=pd.DataFrame(),
                    status="NO_REBALANCE",
                    reason_codes=("MIN_HOLD_HYSTERESIS_LOCK",),
                )

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    candidate_codes = [
        c
        for c in dict.fromkeys([long_bond_code, mid_bond_code, short_bond_code, cash_code])
        if c in meta_by_code
    ]
    prices = (
        request.data.history(candidate_codes, fields=["close"])
        if candidate_codes
        else pd.DataFrame()
    )
    tradable: set[str] = set()
    if not prices.empty and {"security_code", "close"}.issubset(prices.columns):
        px = pd.to_numeric(prices["close"], errors="coerce").to_numpy(dtype=float)
        tradable = set(prices.loc[np.isfinite(px) & (px > 0.0), "security_code"].astype(str))
    if not tradable:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    def _pick(*codes: str) -> str | None:
        for code in codes:
            if code in meta_by_code and code in tradable:
                return code
        return None

    # 4-quadrant curve + Shibor3M duration mapping
    raw_weights: dict[str, float] = {}
    if rate_diff < -db and not shibor_tight:
        # Bond bull: full long duration (10Y CGB, fallback 5Y CGB)
        target = _pick(long_bond_code, mid_bond_code, cash_code)
        regime = "BULL_STEEP" if steepening else "BULL_FLAT"
        if target:
            raw_weights[target] = 1.0
    elif rate_diff > db and shibor_tight:
        # Bear tightening: defensive short bond / MMF
        regime = "BEAR_TIGHT"
        target = _pick(cash_code, short_bond_code, mid_bond_code)
        if target:
            raw_weights[target] = 1.0
    elif rate_diff > db:
        # Mild bear / steepening selloff: barbell short-duration + MMF
        regime = "BEAR_STEEP" if steepening else "BEAR_FLAT"
        short_leg = _pick(short_bond_code, mid_bond_code, cash_code)
        cash_leg = _pick(cash_code, short_bond_code)
        if short_leg and cash_leg and short_leg != cash_leg:
            raw_weights[short_leg] = 0.50
            raw_weights[cash_leg] = 0.50
        elif cash_leg:
            raw_weights[cash_leg] = 1.0
    else:
        # Deadband neutral zone: 5Y CGB core + short-duration buffer
        regime = "NEUTRAL_DEADBAND"
        mid_leg = _pick(mid_bond_code, long_bond_code, cash_code)
        cash_leg = _pick(cash_code, short_bond_code)
        if mid_leg and cash_leg and mid_leg != cash_leg:
            raw_weights[mid_leg] = 0.70
            raw_weights[cash_leg] = 0.30
        elif mid_leg:
            raw_weights[mid_leg] = 1.0

    capped, cash_w = cap_weights_with_cash(raw_weights, cap=max_single)
    rows = []
    for code, weight in capped.items():
        meta = meta_by_code[code]
        rows.append(
            {
                "security_code": code,
                "sleeve": str(meta["sleeve"]),
                "tracking_index_id": str(meta["tracking_index_id"]),
                "clone_group_id": str(meta["clone_group_id"]),
                "score_raw": float(weight),
                "target_weight": float(weight),
                "regime": regime,
                "cn_10y": cn10_now,
                "cn_10y_ma": cn10_ma,
            }
        )
    ranked = pd.DataFrame(rows)
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason=f"curve_duration_{regime.lower()}",
        cash_target_weight=cash_w,
    )
