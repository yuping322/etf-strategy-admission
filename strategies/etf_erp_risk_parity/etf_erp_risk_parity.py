"""Macro Equity Risk Premium (ERP = 1/PE_TTM - CN10Y) Tilted Stock-Bond-Gold Risk Parity."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Tilt inverse-volatility stock-bond-gold weights using lagged ERP rolling percentile."""
    signal = request.runtime.signal_config
    vol_window = max(15, int(signal.get("vol_window", 60)))
    erp_window = max(20, int(signal.get("erp_percentile_window", 1210)))
    min_erp_obs = max(10, int(signal.get("min_erp_observations", 240)))
    max_staleness_days = max(1, int(signal.get("max_macro_staleness_days", 20)))
    use_trend_guard = bool(signal.get("use_trend_guard", False))
    trend_ma_window = max(20, int(signal.get("trend_ma_window", 120)))
    vol_floor = max(1e-4, float(signal.get("vol_floor", 0.045)))
    raw_eq = signal.get("equity_codes", ["510300.SH", "510500.SH", "510880.SH"])
    equity_codes = [str(c).strip() for c in raw_eq]
    gold_code = str(signal.get("gold_code", "518880.SH")).strip()
    bond_code = str(signal.get("bond_code", "511010.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.65))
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
        bond_df = request.data.dataset("macro_bond_yield")
    except KeyError:
        bond_df = pd.DataFrame()
    try:
        val_df = request.data.dataset("index_valuation")
    except KeyError:
        val_df = pd.DataFrame()

    if (
        bond_df.empty
        or val_df.empty
        or not {"trade_date", "cn_10y"}.issubset(bond_df.columns)
        or not {"trade_date", "pe_ttm"}.issubset(val_df.columns)
    ):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("MACRO_VALUATION_DATA_UNAVAILABLE",),
        )

    as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()
    bdf = bond_df[["trade_date", "cn_10y"]].copy()
    bdf_dt = pd.to_datetime(bdf["trade_date"], errors="coerce")
    if bdf_dt.dt.tz is not None:
        bdf_dt = bdf_dt.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    bdf["trade_date"] = bdf_dt.dt.normalize().astype("datetime64[ns]")
    bdf = bdf.loc[bdf["trade_date"] <= as_of_ts]
    bdf["cn_10y"] = pd.to_numeric(bdf["cn_10y"], errors="coerce").replace(
        [np.inf, -np.inf], np.nan
    )
    bdf = bdf.dropna().sort_values("trade_date").drop_duplicates("trade_date", keep="last")

    vdf = val_df.copy()
    vdf_dt = pd.to_datetime(vdf["trade_date"], errors="coerce")
    if vdf_dt.dt.tz is not None:
        vdf_dt = vdf_dt.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    vdf["trade_date"] = vdf_dt.dt.normalize().astype("datetime64[ns]")
    vdf = vdf.loc[vdf["trade_date"] <= as_of_ts]
    vdf["pe_ttm"] = pd.to_numeric(vdf["pe_ttm"], errors="coerce").replace(
        [np.inf, -np.inf], np.nan
    )
    vdf = vdf.dropna(subset=["trade_date", "pe_ttm"])
    vdf = vdf.loc[(vdf["pe_ttm"] > 3.0) & (vdf["pe_ttm"] < 150.0)]
    if "index_code" in vdf.columns:
        v_daily = vdf.groupby("trade_date", as_index=False)["pe_ttm"].mean()
    else:
        v_daily = (
            vdf[["trade_date", "pe_ttm"]]
            .sort_values("trade_date")
            .drop_duplicates("trade_date", keep="last")
        )

    if bdf.empty or v_daily.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_ERP_HISTORY",),
        )

    max_val_staleness_days = int(
        signal.get("max_valuation_staleness_days", max(max_staleness_days, 45))
    )
    # Align daily bond yields (left) with causal backward-asof valuation (daily or monthly)
    merged = pd.merge_asof(
        bdf.sort_values("trade_date"),
        v_daily.sort_values("trade_date"),
        on="trade_date",
        direction="backward",
        tolerance=pd.Timedelta(days=max_val_staleness_days),
    ).dropna()

    if merged.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_ERP_HISTORY",),
        )

    # Strictly exclude rows on/after as_of_date (avoid double-lagging PIT T-1).
    merged = merged.loc[merged["trade_date"] < as_of_ts].copy()

    if len(merged) < min_erp_obs:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_ERP_HISTORY",),
        )

    latest_val_dt = v_daily.loc[v_daily["trade_date"] < as_of_ts, "trade_date"].max()
    latest_bond_dt = bdf.loc[bdf["trade_date"] < as_of_ts, "trade_date"].max()
    if (
        pd.isna(latest_val_dt)
        or int((as_of_ts - pd.Timestamp(latest_val_dt).normalize()).days) > max_val_staleness_days
        or pd.isna(latest_bond_dt)
        or int((as_of_ts - pd.Timestamp(latest_bond_dt).normalize()).days) > max_staleness_days
    ):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("STALE_MACRO_ERP_DATA",),
        )

    cn_10y_tail = merged["cn_10y"].tail(erp_window).to_numpy(dtype=float)
    if (
        not np.isfinite(cn_10y_tail).all()
        or np.any(np.abs(cn_10y_tail) > 30.0)
        or np.any((cn_10y_tail > 0.0) & (cn_10y_tail < 0.05))
    ):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INVALID_MACRO_UNIT",),
        )

    merged["erp"] = (1.0 / merged["pe_ttm"]) - (merged["cn_10y"] / 100.0)
    erp_tail = merged["erp"].tail(erp_window).to_numpy(dtype=float)
    erp_now = float(erp_tail[-1])
    erp_pct = float(np.mean(erp_tail < erp_now))

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    target_codes = [c for c in [*equity_codes, gold_code, bond_code] if c in meta_by_code]
    prices = request.data.history(target_codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    min_bars = max(vol_window + 1, trend_ma_window if use_trend_guard else vol_window + 1)
    inv_vol: dict[str, float] = {}
    eq_set = set(equity_codes)
    eq_mult = 0.40 + 1.20 * erp_pct

    for code in target_codes:
        series = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
        )
        arr = series.to_numpy(dtype=float)
        if len(arr) < min_bars or not np.isfinite(arr).all() or (arr <= 0.0).any():
            continue
        rets = np.diff(arr[-(vol_window + 1) :]) / arr[-(vol_window + 1) : -1]
        ann_vol = float(np.std(rets, ddof=1) * math.sqrt(243.0))
        if not math.isfinite(ann_vol) or ann_vol <= 1e-6:
            continue
        iv = 1.0 / max(ann_vol, vol_floor)
        below_ma = use_trend_guard and float(arr[-1]) < float(np.mean(arr[-trend_ma_window:]))
        if code in eq_set:
            iv *= eq_mult
            if below_ma:
                iv *= 0.35
        elif code == gold_code and below_ma:
            iv *= 0.50
        inv_vol[code] = iv

    if not inv_vol:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    tot = sum(inv_vol.values())
    final_weights = {c: min(v / tot, max_single) for c, v in inv_vol.items()}
    max_sleeve = (
        float(request.runtime.max_sleeve_weight)
        if getattr(request.runtime, "max_sleeve_weight", None) is not None
        else 1.0
    )
    if max_sleeve < 1.0:
        by_sleeve: dict[str, list[str]] = {}
        for c in final_weights:
            by_sleeve.setdefault(str(meta_by_code[c]["sleeve"]), []).append(c)
        for sleeve_codes in by_sleeve.values():
            s_sum = sum(final_weights[c] for c in sleeve_codes)
            if s_sum > max_sleeve + 1e-12:
                scale = max_sleeve / s_sum
                for c in sleeve_codes:
                    final_weights[c] *= scale
    # Route residual to bond_code within both max_single and max_sleeve caps.
    used = sum(final_weights.values())
    if used < 1.0 - 1e-12 and bond_code in final_weights:
        b_sleeve = str(meta_by_code[bond_code]["sleeve"])
        b_sleeve_used = sum(
            w for c, w in final_weights.items() if str(meta_by_code[c]["sleeve"]) == b_sleeve
        )
        room = min(
            max(0.0, max_single - final_weights[bond_code]),
            max(0.0, max_sleeve - b_sleeve_used),
        )
        final_weights[bond_code] += min(1.0 - used, room)

    obs_rows = [
        {
            "security_code": c,
            "erp_now": erp_now,
            "erp_pct": erp_pct,
            "eq_mult": eq_mult,
            "score_raw": float(inv_vol[c]),
        }
        for c in sorted(inv_vol)
    ]
    target_rows: list[dict[str, Any]] = []
    for code, weight in sorted(final_weights.items()):
        if weight <= 1e-12:
            continue
        meta = meta_by_code[code]
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(inv_vol.get(code, 0.0)),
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
        rebalance_reason="erp_risk_parity_monthly",
        cash_target_weight=cash_target,
    )
