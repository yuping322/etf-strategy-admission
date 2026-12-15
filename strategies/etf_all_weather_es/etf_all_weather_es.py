"""All-Weather Expected Shortfall (ES) and Downside-Volatility ETF allocation."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Compute monthly inverse tail-risk or downside-std weights on trading-day returns."""
    signal = request.runtime.signal_config
    es_window = max(5, int(signal.get("es_window", 120)))
    tail_alpha = float(signal.get("tail_alpha", 0.01))
    es_floor = max(1e-8, float(signal.get("es_floor", 1e-4)))
    risk_metric = str(signal.get("risk_metric", "expected_shortfall")).strip().lower()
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
        series = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
            .tail(es_window + 1)
        )
        if len(series) < es_window + 1 or (series <= 0).any():
            continue
        returns = series.pct_change().dropna().to_numpy(dtype=float)
        returns = returns[np.isfinite(returns)]
        if len(returns) < es_window:
            continue
        returns = returns[-es_window:]
        if risk_metric == "downside_std":
            neg = np.minimum(returns, 0.0)
            risk_val = max(float(np.sqrt(np.mean(neg**2))), es_floor)
        else:
            k = max(1, math.ceil(len(returns) * tail_alpha))
            worst_mean = float(np.mean(np.sort(returns)[:k]))
            risk_val = max(-worst_mean, es_floor)
        if math.isfinite(risk_val) and risk_val > 0:
            es_raw[code] = risk_val
            es_inv[code] = 1.0 / risk_val

    if not es_inv:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_ES_HISTORY",),
        )

    weights = cap_weights(es_inv, request.runtime.max_single_etf_weight)
    invested = sum(weights.values())
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-9 else None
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
        rebalance_reason="all_weather_downside_std_monthly"
        if risk_metric == "downside_std"
        else "all_weather_es_monthly",
        cash_target_weight=cash_target,
    )


def cap_weights(weights: dict[str, float], max_weight: float | None) -> dict[str, float]:
    clean = {key: max(float(value), 0.0) for key, value in weights.items() if float(value) > 0}
    total = sum(clean.values())
    if total <= 0:
        return {}
    clean = {key: value / total for key, value in clean.items()}
    if max_weight is None:
        return clean
    cap = float(max_weight)
    if not 0 < cap <= 1:
        raise ValueError("max_single_etf_weight must be in (0,1]")
    if cap >= 1.0:
        return clean
    if len(clean) * cap < 1.0 - 1e-9:
        # Strictly enforce cap even when fewer assets exist; park remainder in cash.
        return {key: cap for key in clean}
    for _ in range(len(clean) + 2):
        over = {key: value for key, value in clean.items() if value > cap + 1e-12}
        if not over:
            break
        excess = sum(value - cap for value in over.values())
        for key in over:
            clean[key] = cap
        under = [key for key in clean if key not in over]
        if not under:
            break
        base = sum(clean[key] for key in under)
        if base <= 0:
            inc = excess / len(under)
            for key in under:
                clean[key] += inc
        else:
            for key in under:
                clean[key] += excess * clean[key] / base
    total = sum(clean.values())
    return {key: value / total for key, value in clean.items()} if total > 0 else {}
