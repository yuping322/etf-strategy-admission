"""#26 Zero-Gold A-Share Dividend + Rate Curve Duration Dumbbell."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Pair trend-gated domestic dividend ETFs with lagged CN10Y bond duration rotation."""
    signal = request.runtime.signal_config
    div_codes = tuple(
        str(c).strip()
        for c in signal.get("dividend_codes", ["510880.SH", "512890.SH", "515080.SH"])
    )
    long_bond_code = str(signal.get("long_bond_code", "511260.SH")).strip()
    mid_bond_code = str(signal.get("mid_bond_code", "511010.SH")).strip()
    short_bond_code = str(signal.get("short_bond_code", "511360.SH")).strip()
    cash_code = str(signal.get("cash_code", "511880.SH")).strip()

    div_weight_budget = float(np.clip(float(signal.get("dividend_budget", 0.25)), 0.0, 0.50))
    div_ma_window = max(20, int(signal.get("dividend_ma_window", 120)))
    rate_ma_window = max(15, int(signal.get("rate_ma_window", 60)))
    rate_lag = max(1, int(signal.get("rate_lag_sessions", 1)))
    deadband_bps = max(0.0, float(signal.get("deadband_bps", 5.0)))
    max_staleness_days = max(1, int(signal.get("max_macro_staleness_days", 15)))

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
    mdf["cn_10y"] = (
        pd.to_numeric(mdf["cn_10y"], errors="coerce").replace([np.inf, -np.inf], np.nan).ffill()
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

    cn10_now = float(lagged["cn_10y"].iloc[-1])
    cn10_ma = float(lagged["cn_10y"].tail(rate_ma_window).mean())
    rate_diff = cn10_now - cn10_ma
    db = deadband_bps / 100.0

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    candidate_codes = [
        c
        for c in dict.fromkeys(
            [*div_codes, long_bond_code, mid_bond_code, short_bond_code, cash_code]
        )
        if c in meta_by_code
    ]
    prices = (
        request.data.history(candidate_codes, fields=["close"])
        if candidate_codes
        else pd.DataFrame()
    )
    if prices.empty or not {"trade_date", "security_code", "close"}.issubset(prices.columns):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    px = prices.copy()
    px["trade_date"] = pd.to_datetime(px["trade_date"])
    px["close"] = pd.to_numeric(px["close"], errors="coerce")
    close_wide = (
        px.pivot_table(index="trade_date", columns="security_code", values="close", aggfunc="last")
        .sort_index()
        .replace([np.inf, -np.inf], np.nan)
    )
    tradable = {c for c in close_wide.columns if close_wide[c].dropna().size >= 20}
    if not tradable:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    # 1. Trend-gated domestic dividend sleeve (zero gold, zero US)
    active_divs: list[str] = []
    for code in div_codes:
        if code not in tradable or code not in meta_by_code:
            continue
        series = close_wide[code].dropna()
        if len(series) >= div_ma_window and float(series.iloc[-1]) > float(
            series.tail(div_ma_window).mean()
        ):
            active_divs.append(code)

    weights: dict[str, float] = {}
    if active_divs:
        per_div = div_weight_budget / len(active_divs)
        for code in active_divs:
            weights[code] = per_div

    bond_budget = max(0.0, 1.0 - sum(weights.values()))

    def _pick(*codes: str) -> str | None:
        for code in codes:
            if code in meta_by_code and code in tradable:
                return code
        return None

    # 2. Duration sleeve (rate trend with deadband)
    if rate_diff < -db:
        leg = _pick(long_bond_code, mid_bond_code, cash_code)
        if leg:
            weights[leg] = weights.get(leg, 0.0) + bond_budget
    elif rate_diff > db:
        leg = _pick(cash_code, short_bond_code, mid_bond_code)
        if leg:
            weights[leg] = weights.get(leg, 0.0) + bond_budget
    else:
        mid_leg = _pick(mid_bond_code, long_bond_code, cash_code)
        cash_leg = _pick(cash_code, short_bond_code)
        if mid_leg and cash_leg and mid_leg != cash_leg:
            weights[mid_leg] = weights.get(mid_leg, 0.0) + bond_budget * 0.70
            weights[cash_leg] = weights.get(cash_leg, 0.0) + bond_budget * 0.30
        elif mid_leg:
            weights[mid_leg] = weights.get(mid_leg, 0.0) + bond_budget

    cash_target = max(0.0, 1.0 - sum(weights.values()))
    rows = []
    for code, w in weights.items():
        if w <= 1e-12:
            continue
        meta = meta_by_code[code]
        rows.append(
            {
                "security_code": code,
                "sleeve": str(meta["sleeve"]),
                "tracking_index_id": str(meta["tracking_index_id"]),
                "clone_group_id": str(meta["clone_group_id"]),
                "score_raw": float(w),
                "target_weight": float(w),
            }
        )
    ranked = pd.DataFrame(rows)
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="dividend_duration_dumbbell",
        cash_target_weight=cash_target,
    )
