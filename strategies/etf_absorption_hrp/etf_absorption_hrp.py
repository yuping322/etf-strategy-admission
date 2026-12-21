"""Eigenvalue Absorption-Ratio Systemic-Risk Guarded Global HRP Strategy."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from etf_strategy_admission.portfolio.enhancements import (
    compute_absorption_ratio_zscore,
    compute_hrp_weights,
)
from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _cap_and_normalize(
    weights: dict[str, float], budget: float, max_single: float
) -> dict[str, float]:
    """Iteratively cap weights at ``max_single`` while preserving up to ``budget`` total."""
    if not weights or budget <= 1e-12:
        return {}
    rem = {k: float(v) for k, v in weights.items() if float(v) > 1e-12}
    fixed: dict[str, float] = {}
    rem_budget = float(budget)
    while rem and rem_budget > 1e-12:
        tot = sum(rem.values())
        if tot <= 1e-12:
            break
        over = [k for k, v in rem.items() if (v / tot) * rem_budget > max_single + 1e-12]
        if not over:
            for k, v in rem.items():
                fixed[k] = (v / tot) * rem_budget
            break
        for k in over:
            fixed[k] = max_single
            rem_budget = max(0.0, rem_budget - max_single)
            rem.pop(k)
    return fixed


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Allocate risky ETFs via HRP and modulate risk budget via Absorption Ratio Z-score."""
    signal = request.runtime.signal_config
    cov_window = max(20, int(signal.get("cov_window", 120)))
    corr_window = max(20, int(signal.get("corr_window", 40)))
    fast_window = max(3, int(signal.get("fast_window", 10)))
    slow_window = max(30, int(signal.get("slow_window", 120)))
    n_eigs = max(1, int(signal.get("n_eigs", 2)))
    min_risky_assets = max(2, int(signal.get("min_risky_assets", 4)))
    ar_z_high = float(signal.get("ar_z_high", 1.2))
    ar_z_mid = float(signal.get("ar_z_mid", 0.5))
    rb_normal = float(signal.get("risk_budget_normal", 0.65))
    rb_mid = float(signal.get("risk_budget_mid", 0.45))
    rb_high = float(signal.get("risk_budget_high", 0.25))
    gb_mid = float(signal.get("gold_boost_mid", 0.05))
    gb_high = float(signal.get("gold_boost_high", 0.15))
    gold_code = str(signal.get("gold_security_code", "518880.SH")).strip()
    defensive_code = str(signal.get("defensive_security_code", "511010.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.45))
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

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    codes = sorted(meta_by_code)
    prices = request.data.history(codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    risky_codes = [c for c in codes if c != defensive_code]
    ret_series: dict[str, pd.Series] = {}
    for code in risky_codes:
        s = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .set_index("trade_date")["close"]
            .dropna()
            .astype(float)
        )
        if len(s) >= cov_window + 1 and (s > 0).all():
            ret_series[code] = s.pct_change().dropna()

    if len(ret_series) < min_risky_assets:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    full_rets = pd.DataFrame(ret_series).sort_index()
    cov_rets = full_rets.tail(cov_window).dropna(how="any")
    if len(cov_rets) < max(15, cov_window // 2):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    ar_z = compute_absorption_ratio_zscore(
        full_rets,
        corr_window=corr_window,
        fast_window=fast_window,
        slow_window=slow_window,
        n_eigs=n_eigs,
        min_assets=min(4, max(2, full_rets.shape[1])),
    )
    z_val = float(ar_z) if ar_z is not None and math.isfinite(float(ar_z)) else 0.0
    if z_val > ar_z_high:
        risk_budget, gold_boost, reason = rb_high, gb_high, "absorption_hrp_high_coupling"
    elif z_val > ar_z_mid:
        risk_budget, gold_boost, reason = rb_mid, gb_mid, "absorption_hrp_elevated_coupling"
    else:
        risk_budget, gold_boost, reason = rb_normal, 0.0, "absorption_hrp_normal"

    cov = cov_rets.cov() * 243.0
    hrp_w = compute_hrp_weights(cov)
    raw_risky = {
        str(c): float(w) for c, w in hrp_w.items() if math.isfinite(float(w)) and float(w) > 1e-12
    }
    final_weights = _cap_and_normalize(raw_risky, min(max(risk_budget, 0.0), 1.0), max_single)

    if gold_boost > 1e-12 and gold_code in meta_by_code:
        final_weights[gold_code] = min(max_single, final_weights.get(gold_code, 0.0) + gold_boost)
        tot_risky = sum(final_weights.values())
        if tot_risky > 1.0:
            scale = 1.0 / tot_risky
            final_weights = {c: w * scale for c, w in final_weights.items()}

    used = sum(final_weights.values())
    idle = max(0.0, 1.0 - used)
    if idle > 1e-12 and defensive_code in meta_by_code:
        def_w = min(idle, max_single)
        if def_w > 1e-12:
            final_weights[defensive_code] = final_weights.get(defensive_code, 0.0) + def_w

    obs_rows: list[dict[str, Any]] = []
    for code in sorted(cov_rets.columns):
        meta = meta_by_code[code]
        ann_vol = float(cov_rets[code].std(ddof=1) * math.sqrt(243.0))
        obs_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "ann_vol": ann_vol,
                "score_raw": float(hrp_w.get(code, 0.0)),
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
        rebalance_reason=reason,
        cash_target_weight=cash_target,
    )
