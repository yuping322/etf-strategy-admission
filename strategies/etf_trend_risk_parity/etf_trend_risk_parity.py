"""Trend-filtered inverse-volatility cross-asset risk parity allocation."""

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
    """Compute monthly inverse-volatility weights with MA120/60d trend circuit breaker."""
    signal = request.runtime.signal_config
    vol_window = max(10, int(signal.get("vol_window", 60)))
    trend_ma_window = max(15, int(signal.get("trend_ma_window", 120)))
    mom_window = max(10, int(signal.get("mom_window", 60)))
    vol_floor = max(1e-4, float(signal.get("vol_floor", 0.045)))
    defensive_code = str(signal.get("defensive_security_code", "511010.SH")).strip()
    raw_def_list = signal.get("defensive_security_codes", [defensive_code, "511880.SH"])
    defensive_codes = list(
        dict.fromkeys(str(c).strip() for c in raw_def_list if str(c).strip())
    )
    defensive_set = set(defensive_codes)
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.35))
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
            reason_codes=("INSUFFICIENT_TRP_HISTORY",),
        )

    min_bars = max(vol_window + 1, trend_ma_window, mom_window + 1)
    inv_vol: dict[str, float] = {}
    trend_pass: dict[str, bool] = {}
    obs_rows: list[dict[str, Any]] = []

    for code in codes:
        if code in defensive_set:
            continue
        series = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
        )
        if len(series) < min_bars or (series <= 0).any() or not np.isfinite(series).all():
            continue

        arr = series.to_numpy(dtype=float)
        rets = np.diff(arr[-(vol_window + 1) :]) / arr[-(vol_window + 1) : -1]
        ann_vol = float(np.std(rets, ddof=1) * math.sqrt(243.0))
        if not math.isfinite(ann_vol) or ann_vol <= 1e-6:
            continue
        eff_vol = max(ann_vol, vol_floor)
        inv_v = 1.0 / eff_vol

        latest = float(arr[-1])
        ma_val = float(np.mean(arr[-trend_ma_window:]))
        ret_mom = float(arr[-1] / arr[-(mom_window + 1)] - 1.0)
        is_on = (latest > ma_val) or (ret_mom > 0.0)

        inv_vol[code] = inv_v
        trend_pass[code] = is_on
        meta = meta_by_code[code]
        obs_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "ann_vol": ann_vol,
                "score_raw": inv_v,
                "ret_mom": ret_mom,
                "trend_pass": bool(is_on),
            }
        )

    if not inv_vol:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_TRP_HISTORY",),
        )

    max_sleeve = (
        float(request.runtime.max_sleeve_weight)
        if getattr(request.runtime, "max_sleeve_weight", None) is not None
        else 1.0
    )
    capped_base = _cap_weights(inv_vol, max_single)
    final_weights: dict[str, float] = {
        code: w_base for code, w_base in capped_base.items() if trend_pass.get(code, False)
    }
    _cap_sleeve_weights(final_weights, meta_by_code, max_sleeve)

    used = sum(final_weights.values())
    idle = max(0.0, 1.0 - used)
    def_ladder = [c for c in defensive_codes if c in meta_by_code]
    for dcode in def_ladder:
        if idle <= 1e-12:
            break
        d_sleeve = str(meta_by_code[dcode]["sleeve"])
        sleeve_used = sum(
            w for c, w in final_weights.items() if str(meta_by_code[c]["sleeve"]) == d_sleeve
        )
        sleeve_room = max(0.0, max_sleeve - sleeve_used)
        room = min(max(0.0, max_single - final_weights.get(dcode, 0.0)), sleeve_room)
        def_w = min(idle, room)
        if def_w > 1e-12:
            final_weights[dcode] = final_weights.get(dcode, 0.0) + def_w
            idle -= def_w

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
        rebalance_reason="trend_risk_parity_monthly",
        cash_target_weight=cash_target,
    )


def _cap_weights(raw_weights: dict[str, float], max_single: float) -> dict[str, float]:
    """Normalize and iteratively redistribute capped weights without exceeding max_single."""
    positive = {k: float(v) for k, v in raw_weights.items() if float(v) > 0}
    if not positive:
        return {}
    total = sum(positive.values())
    weights = {k: v / total for k, v in positive.items()}
    if max_single <= 0 or max_single >= 1.0:
        return weights
    capped: dict[str, float] = {}
    remaining = dict(weights)
    budget = 1.0
    while remaining:
        rem_total = sum(remaining.values())
        if rem_total <= 0:
            break
        scaled = {k: v / rem_total * budget for k, v in remaining.items()}
        over = [k for k, v in scaled.items() if v > max_single + 1e-12]
        if not over:
            capped.update(scaled)
            break
        for k in over:
            capped[k] = max_single
            budget = max(0.0, budget - max_single)
            remaining.pop(k, None)
    return capped


def _cap_sleeve_weights(
    weights: dict[str, float],
    meta_by_code: dict[str, pd.Series],
    max_sleeve: float,
) -> None:
    """Proportionally trim any sleeve exceeding max_sleeve in place."""
    if max_sleeve >= 1.0 - 1e-12:
        return
    by_sleeve: dict[str, list[str]] = {}
    for code, w in weights.items():
        if w > 1e-12 and code in meta_by_code:
            by_sleeve.setdefault(str(meta_by_code[code]["sleeve"]), []).append(code)
    for sleeve_codes in by_sleeve.values():
        total = sum(weights[c] for c in sleeve_codes)
        if total > max_sleeve + 1e-12:
            factor = max_sleeve / total
            for c in sleeve_codes:
                weights[c] = weights[c] * factor
