"""Macro Yield-Curve (CN 10Y-2Y) + USD/CNH + SHIBOR 3M + CSI300 ERP All-Weather Allocation."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _clean_series(frame: pd.DataFrame, col: str, default: float) -> pd.Series:
    if col not in frame.columns:
        return pd.Series(default, index=frame.index, dtype=float)
    s = pd.to_numeric(frame[col], errors="coerce").replace([np.inf, -np.inf], np.nan).ffill()
    return s.fillna(default)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Allocate across A-share, US equity, gold, commodity, and CGB bonds via macro curve/FX/ERP."""
    signal = request.runtime.signal_config
    ma_window = max(15, int(signal.get("macro_ma_window", 60)))
    macro_lag = max(1, int(signal.get("macro_lag_sessions", 1)))
    max_staleness_days = max(1, int(signal.get("max_macro_staleness_days", 15)))
    erp_threshold = float(signal.get("erp_threshold", 5.0))
    shibor_tol = float(signal.get("shibor_tolerance", 0.10))
    spread_comm_thresh = float(signal.get("spread_commodity_threshold", 0.30))

    div_code = str(signal.get("dividend_code", "510880.SH")).strip()
    csi300_code = str(signal.get("csi300_code", "510300.SH")).strip()
    ndx_code = str(signal.get("nasdaq_code", "513100.SH")).strip()
    sp500_code = str(signal.get("sp500_code", "513500.SH")).strip()
    gold_code = str(signal.get("gold_code", "518880.SH")).strip()
    comm_code = str(signal.get("commodity_code", "510170.SH")).strip()
    bond_code = str(signal.get("bond_code", "511010.SH")).strip()

    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.55))
    )
    raw_max_sleeve = getattr(request.runtime, "max_sleeve_weight", None)
    max_sleeve = float(raw_max_sleeve) if raw_max_sleeve is not None else 1.0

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

    try:
        val_df = request.data.dataset("index_valuation")
    except KeyError:
        val_df = pd.DataFrame()
    if val_df.empty or not {"trade_date", "pe_ttm"}.issubset(val_df.columns):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("INDEX_VALUATION_UNAVAILABLE",),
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

    vdf = val_df.copy()
    vdf["trade_date"] = pd.to_datetime(vdf["trade_date"])
    vdf = vdf.loc[vdf["trade_date"].dt.normalize() <= as_of_ts]
    vdf = vdf.sort_values("trade_date").drop_duplicates(subset=["trade_date"], keep="last")
    vdf["pe_ttm"] = (
        pd.to_numeric(vdf["pe_ttm"], errors="coerce").replace([np.inf, -np.inf], np.nan).ffill()
    )
    vdf = vdf.dropna(subset=["pe_ttm"])

    if mdf.empty or vdf.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_HISTORY",),
        )

    # Strictly apply T - macro_lag without double-lagging PIT-filtered T-1 tables.
    last_m_dt = pd.Timestamp(mdf["trade_date"].iloc[-1]).normalize()
    eff_drop_m = macro_lag if last_m_dt == as_of_ts else max(0, macro_lag - 1)
    if len(mdf) < ma_window + eff_drop_m:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_HISTORY",),
        )
    lagged_m = mdf.iloc[:-eff_drop_m] if eff_drop_m > 0 else mdf
    latest_m_dt = pd.Timestamp(lagged_m["trade_date"].iloc[-1]).normalize()
    if int((as_of_ts - latest_m_dt).days) > max_staleness_days:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("STALE_MACRO_BOND_YIELD",),
        )

    last_v_dt = pd.Timestamp(vdf["trade_date"].iloc[-1]).normalize()
    eff_drop_v = macro_lag if last_v_dt == as_of_ts else max(0, macro_lag - 1)
    if len(vdf) <= eff_drop_v:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_VALUATION_HISTORY",),
        )
    lagged_v = vdf.iloc[:-eff_drop_v] if eff_drop_v > 0 else vdf
    latest_v_dt = pd.Timestamp(lagged_v["trade_date"].iloc[-1]).normalize()
    max_val_staleness_days = max(
        5, int(signal.get("max_valuation_staleness_days", max(max_staleness_days, 45)))
    )
    if int((as_of_ts - latest_v_dt).days) > max_val_staleness_days:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("STALE_INDEX_VALUATION",),
        )

    if "cn_10y_2y_spread" in lagged_m.columns:
        cn_sp_s = _clean_series(lagged_m, "cn_10y_2y_spread", 0.5)
    elif "cn_2y" in lagged_m.columns:
        cn_2y_s = _clean_series(lagged_m, "cn_2y", float(lagged_m["cn_10y"].iloc[-1]) - 0.5)
        cn_sp_s = lagged_m["cn_10y"] - cn_2y_s
    else:
        cn_sp_s = pd.Series(0.5, index=lagged_m.index, dtype=float)

    fx_s = _clean_series(lagged_m, "usd_cnh", 7.0)
    sh_s = _clean_series(lagged_m, "shibor_3m", 2.5)

    cn_sp = float(cn_sp_s.iloc[-1])
    cn_sp_ma = float(cn_sp_s.tail(ma_window).mean())
    fx_now = float(fx_s.iloc[-1])
    fx_ma = float(fx_s.tail(ma_window).mean())
    sh_now = float(sh_s.iloc[-1])
    sh_ma = float(sh_s.tail(ma_window).mean())
    cn10 = float(lagged_m["cn_10y"].iloc[-1])
    pe_ttm = float(lagged_v["pe_ttm"].iloc[-1])
    erp = (100.0 / max(5.0, pe_ttm)) - cn10

    cn_bull = (cn_sp > cn_sp_ma) and (sh_now <= sh_ma + shibor_tol)
    rmb_weak = fx_now > fx_ma
    erp_cheap = erp > erp_threshold

    a_w = 0.28 if (cn_bull and erp_cheap) else (0.18 if (cn_bull or erp_cheap) else 0.08)
    us_w = 0.28 if rmb_weak else 0.16
    gold_w = 0.22 if rmb_weak else 0.14
    comm_w = 0.10 if (cn_sp > spread_comm_thresh) else 0.04

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    candidate_codes = [
        c
        for c in dict.fromkeys(
            [div_code, csi300_code, ndx_code, sp500_code, gold_code, comm_code, bond_code]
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

    raw_weights: dict[str, float] = {}

    def _assign_bucket(splits: list[tuple[str, float]], bucket_weight: float) -> None:
        avail = [(c, f) for c, f in splits if c in meta_by_code and c in tradable_codes]
        if not avail or bucket_weight <= 1e-12:
            return
        tot_f = sum(f for _, f in avail)
        for c, f in avail:
            raw_weights[c] = min(max_single, raw_weights.get(c, 0.0) + bucket_weight * (f / tot_f))

    _assign_bucket([(div_code, 0.65), (csi300_code, 0.35)], a_w)
    _assign_bucket([(ndx_code, 0.55), (sp500_code, 0.45)], us_w)
    if gold_code in meta_by_code and gold_code in tradable_codes:
        raw_weights[gold_code] = min(max_single, gold_w)
    if comm_code in meta_by_code and comm_code in tradable_codes:
        raw_weights[comm_code] = min(max_single, comm_w)

    risky_sum = sum(raw_weights.values())
    if risky_sum > 1.0:
        scale = 1.0 / risky_sum
        for c in list(raw_weights):
            raw_weights[c] *= scale
        risky_sum = 1.0

    rem_bond = max(0.0, 1.0 - risky_sum)
    if bond_code in meta_by_code and bond_code in tradable_codes and rem_bond > 1e-12:
        raw_weights[bond_code] = min(max_single, rem_bond)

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

    obs_code = bond_code if bond_code in meta_by_code else sorted(meta_by_code)[0]
    obs_rows = [
        {
            "security_code": obs_code,
            "cn_10y_2y_spread": cn_sp,
            "cn_10y_2y_spread_ma": cn_sp_ma,
            "usd_cnh": fx_now,
            "usd_cnh_ma": fx_ma,
            "shibor_3m": sh_now,
            "shibor_3m_ma": sh_ma,
            "erp_pct": erp,
            "cn_bull": bool(cn_bull),
            "rmb_weak": bool(rmb_weak),
            "erp_cheap": bool(erp_cheap),
        }
    ]

    target_rows: list[dict[str, object]] = []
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

    target_df = pd.DataFrame(target_rows)
    invested = float(target_df["target_weight"].sum()) if not target_df.empty else 0.0
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        target_df,
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="macro_curve_fx_erp_monthly",
        cash_target_weight=cash_target,
    )
