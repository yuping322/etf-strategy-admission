"""Moreira & Muir (JF 2017) Variance-Managed Multi-Asset ETF Barbell."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Scale risky ETFs inversely by trailing realized variance; park excess in bonds."""
    signal = request.runtime.signal_config
    vol_window = max(5, int(signal.get("vol_window", 20)))
    median_window = max(vol_window * 2, int(signal.get("median_window", 240)))
    min_median_sessions = max(vol_window + 5, int(signal.get("min_median_sessions", 60)))
    variance_power = float(signal.get("variance_power", 2.0))
    base_risky_weight = float(signal.get("base_risky_weight", 0.70))
    max_gross_risky = float(signal.get("max_gross_risky_weight", 0.85))
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.45))
    )
    max_single_risky = min(float(signal.get("max_single_risky_weight", 0.25)), max_single)
    scale_min = float(signal.get("scale_min", 0.20))
    scale_max = float(signal.get("scale_max", 1.50))
    defensive_code = str(signal.get("defensive_security_code", "511010.SH")).strip()

    universe = request.data.universe()
    if universe.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("EMPTY_UNIVERSE",),
        )

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    codes = sorted(meta_by_code)
    prices = request.data.history(codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HISTORY",),
        )

    risky_codes = [c for c in codes if c != defensive_code]
    scales: dict[str, float] = {}
    ann_vols: dict[str, float] = {}

    for code in risky_codes:
        s = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .set_index("trade_date")["close"]
            .dropna()
            .astype(float)
        )
        if len(s) < min_median_sessions + 1 or (s <= 0).any():
            continue
        r = s.pct_change().dropna()
        vol_series = r.rolling(vol_window).std(ddof=1).dropna() * math.sqrt(243.0)
        if len(vol_series) < 5:
            continue
        vol_now = max(0.005, float(vol_series.iloc[-1]))
        vol_med = max(0.005, float(vol_series.tail(median_window).median()))
        if not (math.isfinite(vol_now) and math.isfinite(vol_med)):
            continue
        raw_scale = (vol_med / vol_now) ** variance_power
        scales[code] = float(min(scale_max, max(scale_min, raw_scale)))
        ann_vols[code] = vol_now

    if not scales:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_VARIANCE_HISTORY",),
        )

    per_base = base_risky_weight / float(len(scales))
    final_weights: dict[str, float] = {
        c: min(max_single_risky, per_base * s) for c, s in scales.items()
    }
    gross = sum(final_weights.values())
    if gross > max_gross_risky and gross > 1e-12:
        factor = max_gross_risky / gross
        final_weights = {c: v * factor for c, v in final_weights.items()}

    used = sum(final_weights.values())
    idle = max(0.0, 1.0 - used)
    if idle > 1e-12 and defensive_code in meta_by_code:
        def_w = min(idle, max_single)
        if def_w > 1e-12:
            final_weights[defensive_code] = final_weights.get(defensive_code, 0.0) + def_w

    obs_rows: list[dict[str, Any]] = []
    for code in sorted(scales):
        meta = meta_by_code[code]
        obs_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "ann_vol": float(ann_vols.get(code, 0.0)),
                "score_raw": float(scales[code]),
            }
        )

    obs_by_code = {str(r["security_code"]): r for r in obs_rows}
    target_rows: list[dict[str, Any]] = []
    for code, weight in sorted(final_weights.items()):
        if weight <= 1e-12:
            continue
        meta = meta_by_code[code]
        obs = obs_by_code.get(code, {})
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(obs.get("score_raw", 0.0)),
                "ann_vol": float(obs.get("ann_vol", 0.0)),
                "target_weight": float(weight),
            }
        )

    invested = sum(float(r["target_weight"]) for r in target_rows)
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-9 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="vol_managed_mm_monthly",
        cash_target_weight=cash_target,
    )
