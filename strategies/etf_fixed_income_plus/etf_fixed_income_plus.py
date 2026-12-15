"""Fixed-income-plus drift-band and volatility-balanced ETF allocation."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    implementation = str(signal.get("implementation", "static_drift_band_v1")).strip()
    if implementation == "vol_balance_v1":
        return generate_vol_balance_intent(request)
    return generate_static_drift_band_intent(request)


def generate_static_drift_band_intent(request: StrategyRequest) -> IntentBuildResult:
    """Static sleeve weights rebalanced only when relative drift or idle cash exceeds threshold."""
    signal = request.runtime.signal_config
    threshold = float(signal.get("relative_drift_threshold", 0.15))
    max_cash_hold = float(signal.get("max_cash_weight_for_hold", 0.02))
    raw_targets = signal.get("target_weights")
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
    available_codes = set(
        prices.dropna(subset=["close"]).loc[prices["close"] > 0, "security_code"].astype(str)
    )
    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    if isinstance(raw_targets, dict) and raw_targets:
        filtered = {
            str(code): float(weight)
            for code, weight in raw_targets.items()
            if str(code) in meta_by_code and str(code) in available_codes and float(weight) > 0
        }
    else:
        valid_codes = sorted(code for code in meta_by_code if code in available_codes)
        filtered = {code: 1.0 / len(valid_codes) for code in valid_codes} if valid_codes else {}
    if not filtered:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("NO_AVAILABLE_TARGET_CODES",),
        )
    weights = cap_weights(filtered, request.runtime.max_single_etf_weight)
    p_state = request.portfolio_state
    if p_state is not None and p_state.positions:
        held_codes = {code for code, pos in p_state.positions.items() if pos.shares > 0}
        extra_held = held_codes - set(weights)
        max_rel_drift = 0.0
        for code, tw in weights.items():
            cw = p_state.positions[code].weight if code in p_state.positions else 0.0
            rel = abs(cw - tw) / tw if tw > 0 else 0.0
            max_rel_drift = max(max_rel_drift, rel)
        target_invested = sum(weights.values())
        expected_cash = max(0.0, 1.0 - target_invested)
        cash_w = p_state.cash / max(p_state.nav, 1.0)
        cash_ok = (cash_w - expected_cash) <= max_cash_hold
        if not extra_held and max_rel_drift <= threshold and cash_ok:
            obs = _build_obs_frame(meta_by_code, weights, score_label=max_rel_drift)
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=obs,
                status="NO_REBALANCE",
                reason_codes=("DRIFT_WITHIN_BAND",),
            )
    invested = sum(weights.values())
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-9 else None
    rows = _build_target_rows(meta_by_code, weights)
    return make_target_portfolio(
        request,
        rows,
        observations=rows,
        rebalance_reason="static_drift_band",
        cash_target_weight=cash_target,
    )


def generate_vol_balance_intent(request: StrategyRequest) -> IntentBuildResult:
    """Winsorized log-return inverse-variance / inverse-vol allocation with L1 drift threshold."""
    signal = request.runtime.signal_config
    vol_window = max(5, int(signal.get("vol_window", 40)))
    winsor_sigma = float(signal.get("winsorize_sigma", 3.0))
    l1_threshold = float(signal.get("l1_drift_threshold", 0.05))
    max_cash_hold = float(signal.get("max_cash_weight_for_hold", 0.01))
    risk_metric = str(signal.get("risk_metric", "inverse_variance")).strip().lower()
    budgets_raw = signal.get("risk_budgets")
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
    if isinstance(budgets_raw, dict) and budgets_raw:
        budgets = {
            str(code): float(val)
            for code, val in budgets_raw.items()
            if str(code) in meta_by_code and float(val) > 0
        }
    else:
        budgets = {code: 1.0 for code in meta_by_code}
    prices = request.data.history(list(budgets.keys()), fields=["close"])
    raw_weights: dict[str, float] = {}
    for code, budget in budgets.items():
        series = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
            .tail(vol_window + 1)
        )
        if len(series) < vol_window or (series <= 0).any():
            continue
        log_ret = np.log(series / series.shift(1)).dropna().tail(vol_window)
        if len(log_ret) < 2:
            continue
        mu = float(log_ret.mean())
        sd = float(log_ret.std(ddof=1))
        clipped = (
            log_ret.clip(mu - winsor_sigma * sd, mu + winsor_sigma * sd)
            if np.isfinite(sd) and sd > 0
            else log_ret
        )
        var = max(float(clipped.var(ddof=1)), 1e-10)
        if np.isfinite(var) and var > 0:
            denom = float(np.sqrt(var)) if risk_metric == "inverse_vol" else var
            raw_weights[code] = budget / denom
    if not raw_weights:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_VOL_HISTORY",),
        )
    weights = cap_weights(raw_weights, request.runtime.max_single_etf_weight)
    p_state = request.portfolio_state
    if p_state is not None and p_state.positions:
        held_codes = {code for code, pos in p_state.positions.items() if pos.shares > 0}
        all_codes = held_codes | set(weights)
        l1 = sum(
            abs(
                (p_state.positions[c].weight if c in p_state.positions else 0.0)
                - weights.get(c, 0.0)
            )
            for c in all_codes
        )
        target_invested = sum(weights.values())
        expected_cash = max(0.0, 1.0 - target_invested)
        cash_w = p_state.cash / max(p_state.nav, 1.0)
        if l1 <= l1_threshold and (cash_w - expected_cash) <= max_cash_hold:
            obs = _build_obs_frame(meta_by_code, weights, score_label=l1)
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=obs,
                status="NO_REBALANCE",
                reason_codes=("L1_DRIFT_WITHIN_BAND",),
            )
    invested = sum(weights.values())
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-9 else None
    rows = _build_target_rows(meta_by_code, weights)
    return make_target_portfolio(
        request,
        rows,
        observations=rows,
        rebalance_reason="vol_balance_drift_band",
        cash_target_weight=cash_target,
    )


def _build_target_rows(
    meta_by_code: dict[str, pd.Series],
    weights: dict[str, float],
) -> pd.DataFrame:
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
                "score_raw": float(weight),
                "target_weight": float(weight),
            }
        )
    return pd.DataFrame(rows)


def _build_obs_frame(
    meta_by_code: dict[str, pd.Series],
    weights: dict[str, float],
    *,
    score_label: float,
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for code, weight in sorted(weights.items()):
        meta = meta_by_code[code]
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(weight),
                "observed_drift": float(score_label),
            }
        )
    return pd.DataFrame(rows)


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
