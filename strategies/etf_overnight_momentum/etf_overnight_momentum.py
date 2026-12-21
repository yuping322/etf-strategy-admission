"""Overnight Gap Momentum (Lou, Polk & Skouras, JFE 2019) ETF Rotation Strategy."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.portfolio.enhancements import apply_vol_target_bond_overlay
from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Rank ETFs by volatility-scaled overnight gap momentum above MA60 with bond vol-target."""
    signal = request.runtime.signal_config
    fast_window = max(5, int(signal.get("fast_window", 20)))
    slow_window = max(fast_window + 5, int(signal.get("slow_window", 60)))
    vol_window = max(10, int(signal.get("vol_window", 20)))
    trend_ma_window = max(20, int(signal.get("trend_ma_window", 60)))
    top_k = max(1, int(signal.get("top_k", 3)))
    target_vol = float(signal.get("target_vol", 0.12))
    vol_floor = float(signal.get("vol_floor", 0.06))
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
    prices = request.data.history(codes, fields=["open", "close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HISTORY",),
        )

    risky_codes = [c for c in codes if c != defensive_code]
    scores: dict[str, float] = {}
    vols: dict[str, float] = {}
    all_obs_scores: dict[str, float] = {}
    all_obs_vols: dict[str, float] = {}

    min_len = max(slow_window, trend_ma_window) + 2
    for code in risky_codes:
        sub = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .set_index("trade_date")
        )
        if "close" not in sub.columns:
            continue
        c = pd.to_numeric(sub["close"], errors="coerce").dropna()
        if len(c) < min_len or (c <= 0).any():
            continue
        if "open" in sub.columns:
            o = pd.to_numeric(sub["open"], errors="coerce").reindex(c.index).combine_first(c)
        else:
            o = c.copy()
        if (o <= 0).any():
            continue

        r_on = np.log(o / c.shift(1)).dropna()
        r_cc = c.pct_change().dropna()
        if len(r_on) < slow_window or len(r_cc) < vol_window:
            continue
        on_fast = float(r_on.tail(fast_window).sum())
        on_slow = float(r_on.tail(slow_window).sum())
        ann_vol = max(0.05, float(r_cc.tail(vol_window).std(ddof=1) * math.sqrt(243.0)))
        score = (0.5 * on_fast + 0.5 * on_slow) / ann_vol
        if not math.isfinite(score):
            continue

        all_obs_scores[code] = float(score)
        all_obs_vols[code] = float(ann_vol)

        ma_val = float(c.tail(trend_ma_window).mean())
        if float(c.iloc[-1]) > ma_val and score > 0.0:
            scores[code] = float(score)
            vols[code] = float(ann_vol)

    final_weights: dict[str, float] = {}
    if scores:
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]
        selected = [c for c, _ in ranked]
        inv_vols = {c: 1.0 / max(0.08, vols[c]) for c in selected}
        iv_sum = sum(inv_vols.values())
        raw_w = {c: inv_vols[c] / iv_sum for c in selected}
        est_port_vol = sum(raw_w[c] * vols[c] for c in selected)
        adjusted, _ = apply_vol_target_bond_overlay(
            raw_w,
            est_port_vol,
            target_vol=target_vol,
            vol_floor=vol_floor,
            max_scale=1.0,
            defensive_code=defensive_code if defensive_code in meta_by_code else None,
            max_single_weight=max_single,
        )
        for c, w in adjusted.items():
            capped = min(max_single, float(w))
            if capped > 1e-12:
                final_weights[c] = capped
    elif defensive_code in meta_by_code:
        final_weights[defensive_code] = min(1.0, max_single)

    obs_rows: list[dict[str, Any]] = []
    for code in sorted(all_obs_scores):
        meta = meta_by_code[code]
        obs_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "ann_vol": float(all_obs_vols.get(code, 0.0)),
                "score_raw": float(all_obs_scores[code]),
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
        rebalance_reason="overnight_momentum_monthly",
        cash_target_weight=cash_target,
    )
