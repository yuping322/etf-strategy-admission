"""All-Weather Expected Shortfall (ES) inverse tail-risk ETF allocation."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    cap_weights_with_cash,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Compute monthly inverse-ES weights on trading-day simple returns."""
    signal = request.runtime.signal_config
    es_window = max(5, int(signal.get("es_window", 120)))
    tail_alpha = float(signal.get("tail_alpha", 0.01))
    es_floor = max(1e-8, float(signal.get("es_floor", 1e-4)))
    if not 0 < tail_alpha <= 1:
        raise ValueError("tail_alpha must be in (0, 1]")

    universe = request.data.universe()
    if universe.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("EMPTY_UNIVERSE",),
        )

    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    es_inv: dict[str, float] = {}
    es_raw: dict[str, float] = {}
    for code in sorted(meta_by_code):
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        series = (
            pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float).tail(es_window + 1)
        )
        if len(series) < es_window + 1:
            continue
        arr = series.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        returns = pd.Series(arr).pct_change(fill_method=None).dropna().to_numpy(dtype=float)
        returns = returns[np.isfinite(returns)]
        if len(returns) < es_window:
            continue
        returns = returns[-es_window:]
        k = max(1, math.ceil(len(returns) * tail_alpha))
        worst_mean = float(np.mean(np.sort(returns)[:k]))
        # Guard against zero-volatility / flat prices by enforcing es_floor.
        es = max(-worst_mean, es_floor)
        if math.isfinite(es) and es > 0:
            inv_val = 1.0 / es
            if math.isfinite(inv_val) and inv_val > 0:
                es_raw[code] = es
                es_inv[code] = inv_val

    if not es_inv:
        p_state = request.portfolio_state
        held = (
            any(pos.shares > 0 for pos in p_state.positions.values())
            if p_state is not None and p_state.positions
            else False
        )
        if held:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=pd.DataFrame(),
                status="READY",
                cash_target_weight=1.0,
                rebalance_reason="all_weather_es_missing_to_cash",
                reason_codes=("INSUFFICIENT_ES_HISTORY_TO_CASH",),
            )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_ES_HISTORY",),
        )

    weights, cash_w = cap_weights_with_cash(es_inv, request.runtime.max_single_etf_weight)
    rows: list[dict[str, object]] = []
    for code, weight in sorted(weights.items()):
        if weight <= 1e-12:
            continue
        meta = meta_by_code[code]
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(es_inv[code]),
                "expected_shortfall": float(es_raw[code]),
                "target_weight": float(weight),
            }
        )
    frame = pd.DataFrame(rows)
    return make_target_portfolio(
        request,
        frame,
        observations=frame,
        rebalance_reason="all_weather_es_monthly",
        cash_target_weight=cash_w if cash_w > 0.0 else None,
    )


def cap_weights(weights: dict[str, float], max_weight: float | None) -> dict[str, float]:
    capped, _ = cap_weights_with_cash(weights, max_weight)
    return capped
