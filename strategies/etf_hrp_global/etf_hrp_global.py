"""Hierarchical Risk Parity (Marcos Lopez de Prado) global cross-asset ETF allocation."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.portfolio.enhancements import compute_hrp_weights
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


def _cap_and_normalize(
    weights: dict[str, float],
    budget: float,
    max_single: float,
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


def _cap_sleeve_weights(
    weights: dict[str, float],
    meta_by_code: dict[str, pd.Series],
    max_sleeve: float,
) -> dict[str, float]:
    """Scale down any sleeve whose combined weight exceeds ``max_sleeve``."""
    if max_sleeve >= 1.0 - 1e-12 or not weights:
        return dict(weights)
    capped = dict(weights)
    by_sleeve: dict[str, list[str]] = {}
    for code in capped:
        by_sleeve.setdefault(str(meta_by_code[code]["sleeve"]), []).append(code)
    for sleeve_codes in by_sleeve.values():
        s_sum = sum(capped[c] for c in sleeve_codes)
        if s_sum > max_sleeve + 1e-12:
            scale = max_sleeve / s_sum
            for code in sleeve_codes:
                capped[code] *= scale
    return capped


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Allocate monthly across global risky ETFs via HRP with a treasury bond anchor."""
    signal = request.runtime.signal_config
    cov_window = max(20, int(signal.get("cov_window", 120)))
    risk_budget = float(signal.get("risk_budget_weight", 0.55))
    min_risky_assets = max(2, int(signal.get("min_risky_assets", 4)))
    max_stale_calendar_days = max(1, int(signal.get("max_stale_calendar_days", 15)))
    defensive_code = str(signal.get("defensive_security_code", "511010.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.45))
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
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()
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
        closes = s.to_numpy(dtype=float)
        if len(closes) < cov_window + 1 or not np.isfinite(closes).all() or (closes <= 0.0).any():
            continue
        raw_latest = pd.Timestamp(s.index[-1])
        if pd.isna(raw_latest):
            continue
        if raw_latest.tzinfo is not None:
            raw_latest = raw_latest.tz_convert("Asia/Shanghai").tz_localize(None)
        latest_dt = raw_latest.normalize()
        if int((as_of_ts - latest_dt).days) > max_stale_calendar_days:
            continue
        rets = s.pct_change().dropna().tail(cov_window)
        rets_arr = rets.to_numpy(dtype=float)
        if len(rets_arr) < cov_window or not np.isfinite(rets_arr).all():
            continue
        ann_vol = float(np.std(rets_arr, ddof=1) * math.sqrt(243.0))
        if not math.isfinite(ann_vol) or ann_vol <= 1e-6:
            continue
        ret_series[code] = rets

    if len(ret_series) < min_risky_assets:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    ret_df = pd.DataFrame(ret_series).dropna(how="any")
    if len(ret_df) < max(15, cov_window // 2):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    valid_cols = [
        c
        for c in ret_df.columns
        if np.isfinite(ret_df[c].to_numpy(dtype=float)).all()
        and float(ret_df[c].std(ddof=1) * math.sqrt(243.0)) > 1e-6
    ]
    if len(valid_cols) < min_risky_assets:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )
    ret_df = ret_df[valid_cols]

    cov = ret_df.cov() * 243.0
    hrp_w = compute_hrp_weights(cov)
    raw_risky = {
        str(c): float(w)
        for c, w in hrp_w.items()
        if math.isfinite(float(w)) and float(w) > 1e-12
    }
    final_weights = _cap_and_normalize(raw_risky, min(max(risk_budget, 0.0), 1.0), max_single)
    final_weights = _cap_sleeve_weights(final_weights, meta_by_code, max_sleeve)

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

    obs_rows: list[dict[str, Any]] = []
    for code in sorted(ret_df.columns):
        meta = meta_by_code[code]
        ann_vol = float(ret_df[code].std(ddof=1) * math.sqrt(243.0))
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
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="hrp_global_monthly",
        cash_target_weight=cash_target,
    )
