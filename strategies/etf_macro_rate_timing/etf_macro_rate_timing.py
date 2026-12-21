"""CN & US 10Y Treasury Yield Trend Macro Rate-Cycle ETF Allocation."""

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
    """Rotate across bonds, gold, dividend, and US equity via lagged CN/US 10Y yield trends."""
    signal = request.runtime.signal_config
    rate_ma_window = max(15, int(signal.get("rate_ma_window", 60)))
    rate_lag = max(1, int(signal.get("rate_lag_sessions", 1)))
    max_staleness_days = max(1, int(signal.get("max_macro_staleness_days", 15)))
    short_bond_code = str(signal.get("short_bond_code", "511010.SH")).strip()
    long_bond_code = str(signal.get("long_bond_code", "511260.SH")).strip()
    gold_code = str(signal.get("gold_code", "518880.SH")).strip()
    div_code = str(signal.get("dividend_code", "510880.SH")).strip()
    sp500_code = str(signal.get("sp500_code", "513500.SH")).strip()
    ndx_code = str(signal.get("nasdaq_code", "513100.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.55))
    )
    max_sleeve = (
        float(request.runtime.max_sleeve_weight)
        if getattr(request.runtime, "max_sleeve_weight", None) is not None
        else 1.0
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
    if macro_df.empty or not {"trade_date", "cn_10y", "us_10y"}.issubset(macro_df.columns):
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
    mdf["us_10y"] = (
        pd.to_numeric(mdf["us_10y"], errors="coerce").replace([np.inf, -np.inf], np.nan).ffill()
    )
    mdf = mdf.dropna(subset=["cn_10y", "us_10y"])

    if mdf.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_RATE_HISTORY",),
        )

    # Strictly use T - rate_lag observations without double-lagging PIT-filtered T-1 tables.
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

    cn_now = float(lagged["cn_10y"].iloc[-1])
    us_now = float(lagged["us_10y"].iloc[-1])
    cn_ma = float(lagged["cn_10y"].tail(rate_ma_window).mean())
    us_ma = float(lagged["us_10y"].tail(rate_ma_window).mean())

    cn_ease = cn_now < cn_ma
    us_ease = us_now < us_ma

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    candidate_codes = [
        c
        for c in dict.fromkeys(
            [short_bond_code, long_bond_code, gold_code, div_code, sp500_code, ndx_code]
        )
        if c in meta_by_code
    ]
    prices = (
        request.data.history(candidate_codes, fields=["close"])
        if candidate_codes
        else pd.DataFrame()
    )
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    tradable_codes: set[str] = set()
    if "security_code" in prices.columns and "close" in prices.columns:
        px_close = pd.to_numeric(prices["close"], errors="coerce").to_numpy(dtype=float)
        valid_mask = np.isfinite(px_close) & (px_close > 0.0)
        tradable_codes = set(prices.loc[valid_mask, "security_code"].astype(str).unique())
    if not tradable_codes:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    bond_code = (
        long_bond_code
        if (cn_ease and long_bond_code in meta_by_code and long_bond_code in tradable_codes)
        else short_bond_code
    )
    if bond_code not in meta_by_code or bond_code not in tradable_codes:
        bond_code = short_bond_code

    raw_weights: dict[str, float] = {}
    w_bond = 0.55 if cn_ease else 0.40
    w_gold = 0.25 if us_ease else 0.15
    rem_eq = max(0.0, 1.0 - w_bond - w_gold)

    if bond_code in meta_by_code and bond_code in tradable_codes:
        raw_weights[bond_code] = min(w_bond, max_single)
    if gold_code in meta_by_code and gold_code in tradable_codes:
        raw_weights[gold_code] = min(w_gold, max_single)

    eq_splits = [(div_code, 0.40), (sp500_code, 0.35), (ndx_code, 0.25)]
    avail_eq = [
        (c, frac) for c, frac in eq_splits if c in meta_by_code and c in tradable_codes
    ]
    if avail_eq:
        tot_f = sum(frac for _, frac in avail_eq)
        for c, frac in avail_eq:
            raw_weights[c] = min(rem_eq * (frac / tot_f), max_single)

    if max_sleeve < 1.0 - 1e-12:
        by_sleeve: dict[str, list[str]] = {}
        for code in raw_weights:
            by_sleeve.setdefault(str(meta_by_code[code]["sleeve"]), []).append(code)
        for sleeve_codes in by_sleeve.values():
            s_sum = sum(raw_weights[c] for c in sleeve_codes)
            if s_sum > max_sleeve + 1e-12:
                scale = max_sleeve / s_sum
                for code in sleeve_codes:
                    raw_weights[code] *= scale

    obs_rows = [
        {
            "security_code": bond_code if bond_code in meta_by_code else sorted(meta_by_code)[0],
            "cn_10y": cn_now,
            "cn_10y_ma": cn_ma,
            "us_10y": us_now,
            "us_10y_ma": us_ma,
            "cn_ease": bool(cn_ease),
            "us_ease": bool(us_ease),
        }
    ]
    target_rows: list[dict[str, Any]] = []
    for code, weight in sorted(raw_weights.items()):
        if weight <= 1e-12:
            continue
        meta = meta_by_code[code]
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(weight),
                "target_weight": float(weight),
            }
        )

    invested = sum(float(r["target_weight"]) for r in target_rows)
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="macro_rate_timing_monthly",
        cash_target_weight=cash_target,
    )
