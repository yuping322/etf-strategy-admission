"""On-exchange commodity futures ETF CTA trend-following with inverse-vol sizing."""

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


def _has_valid_price(prices: pd.DataFrame, code: str) -> bool:
    """Return True if ``code`` has at least one finite positive close in ``prices``."""
    if prices.empty or "security_code" not in prices.columns or "close" not in prices.columns:
        return False
    closes = pd.to_numeric(
        prices.loc[prices["security_code"].astype(str).eq(code), "close"],
        errors="coerce",
    ).to_numpy(dtype=float)
    return bool(len(closes) > 0 and (np.isfinite(closes) & (closes > 0.0)).any())


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Allocate bi-weekly across uptrending commodity ETFs by inverse volatility."""
    signal = request.runtime.signal_config
    trend_window = max(15, int(signal.get("trend_window", 60)))
    vol_window = max(10, int(signal.get("vol_window", 60)))
    vol_floor = max(1e-4, float(signal.get("vol_floor", 0.05)))
    per_asset_budget = float(signal.get("per_asset_budget", 0.25))
    max_commodity_exposure = float(signal.get("max_commodity_exposure", 0.60))
    defensive_code = str(signal.get("defensive_security_code", "511010.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.40))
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

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    codes = sorted(meta_by_code)
    prices = request.data.history(codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_COMMODITY_HISTORY",),
        )

    min_bars = max(trend_window + 1, vol_window + 1)
    active_inv_vol: dict[str, float] = {}
    obs_rows: list[dict[str, Any]] = []
    valid_count = 0

    for code in codes:
        if code == defensive_code:
            continue
        series = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
        )
        closes = series.to_numpy(dtype=float)
        if len(closes) < min_bars or not np.isfinite(closes).all() or (closes <= 0.0).any():
            continue
        rets = np.diff(closes[-(vol_window + 1) :]) / closes[-(vol_window + 1) : -1]
        ann_vol = float(np.std(rets, ddof=1) * math.sqrt(243.0))
        if not math.isfinite(ann_vol) or ann_vol <= 1e-6:
            continue
        valid_count += 1
        ma_val = float(np.mean(closes[-trend_window:]))
        ret_mom = float(closes[-1] / closes[-(trend_window + 1)] - 1.0)
        is_on = (float(closes[-1]) > ma_val) and (ret_mom > 0.0)
        inv_v = 1.0 / max(ann_vol, vol_floor)
        if is_on:
            active_inv_vol[code] = inv_v

        meta = meta_by_code[code]
        obs_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "ann_vol": ann_vol,
                "ret_mom": ret_mom,
                "trend_pass": bool(is_on),
                "score_raw": inv_v if is_on else 0.0,
            }
        )

    if valid_count == 0:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_COMMODITY_HISTORY",),
        )

    final_weights: dict[str, float] = {}
    if active_inv_vol:
        budget = min(max_commodity_exposure, per_asset_budget * len(active_inv_vol))
        tot_iv = sum(active_inv_vol.values())
        for code, iv in active_inv_vol.items():
            final_weights[code] = min(budget * (iv / tot_iv), max_single)
        if max_sleeve < 1.0 - 1e-12:
            by_sleeve: dict[str, list[str]] = {}
            for code in final_weights:
                by_sleeve.setdefault(str(meta_by_code[code]["sleeve"]), []).append(code)
            for sleeve_codes in by_sleeve.values():
                s_sum = sum(final_weights[c] for c in sleeve_codes)
                if s_sum > max_sleeve + 1e-12:
                    scale = max_sleeve / s_sum
                    for code in sleeve_codes:
                        final_weights[code] *= scale

    used = sum(final_weights.values())
    idle = max(0.0, 1.0 - used)
    if idle > 1e-12 and defensive_code in meta_by_code and _has_valid_price(prices, defensive_code):
        def_sleeve = str(meta_by_code[defensive_code]["sleeve"])
        def_sleeve_used = sum(
            w for c, w in final_weights.items() if str(meta_by_code[c]["sleeve"]) == def_sleeve
        )
        room = min(
            max(0.0, max_single - final_weights.get(defensive_code, 0.0)),
            max(0.0, max_sleeve - def_sleeve_used),
        )
        def_w = min(idle, room)
        if def_w > 1e-12:
            final_weights[defensive_code] = final_weights.get(defensive_code, 0.0) + def_w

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
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="commodity_cta_biweekly",
        cash_target_weight=cash_target,
    )
