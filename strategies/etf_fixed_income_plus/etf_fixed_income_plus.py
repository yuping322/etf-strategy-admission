"""Fixed-income-plus drift-band and volatility-balanced ETF allocation."""

from __future__ import annotations

import math
from collections.abc import Mapping

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    cap_weights_with_cash,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    implementation = str(signal.get("implementation", "static_drift_band_v1")).strip()
    if implementation == "vol_balance_v1":
        return generate_vol_balance_intent(request)
    return generate_static_drift_band_intent(request)


def generate_static_drift_band_intent(request: StrategyRequest) -> IntentBuildResult:
    """Static sleeve weights rebalanced only when relative drift exceeds threshold."""
    signal = request.runtime.signal_config
    threshold = float(signal.get("relative_drift_threshold", 0.15))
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
    clean_prices = prices.copy()
    clean_prices["close"] = pd.to_numeric(clean_prices["close"], errors="coerce")
    available_codes = set(
        clean_prices.loc[
            np.isfinite(clean_prices["close"]) & (clean_prices["close"] > 0), "security_code"
        ].astype(str)
    )
    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    cash_from_missing = 0.0
    if isinstance(raw_targets, Mapping) and raw_targets:
        declared = {
            str(code): float(weight)
            for code, weight in raw_targets.items()
            if math.isfinite(float(weight)) and float(weight) > 0.0
        }
        declared_total = sum(declared.values())
        if declared_total <= 0.0:
            filtered: dict[str, float] = {}
        else:
            norm_declared = {code: w / declared_total for code, w in declared.items()}
            filtered = {
                code: w
                for code, w in norm_declared.items()
                if code in meta_by_code and code in available_codes
            }
            # Missing target sleeves stay in cash instead of scaling up risky sleeves.
            cash_from_missing = max(0.0, 1.0 - sum(filtered.values()))
    else:
        valid_codes = sorted(code for code in meta_by_code if code in available_codes)
        filtered = {code: 1.0 / len(valid_codes) for code in valid_codes} if valid_codes else {}

    if not filtered:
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
                rebalance_reason="static_missing_targets_to_cash",
                reason_codes=("NO_AVAILABLE_TARGET_CODES_TO_CASH",),
            )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("NO_AVAILABLE_TARGET_CODES",),
        )

    risk_budget = max(0.0, 1.0 - cash_from_missing)
    cap = request.runtime.max_single_etf_weight
    if cash_from_missing > 1e-12:
        # Preserve exact target weights for available sleeves; cap any single sleeve if needed.
        weights = dict(filtered)
        if cap is not None:
            cap_val = float(cap)
            if not (0.0 < cap_val <= 1.0):
                raise ValueError("max_single_etf_weight must be in (0,1]")
            weights = {code: min(w, cap_val) for code, w in weights.items() if w > 0}
        cash_w = max(0.0, 1.0 - sum(weights.values()))
    else:
        weights, cash_w = cap_weights_with_cash(filtered, cap)

    p_state = request.portfolio_state
    if p_state is not None and p_state.positions:
        held_codes = {code for code, pos in p_state.positions.items() if pos.shares > 0}
        extra_held = held_codes - set(weights)
        max_rel_drift = 0.0
        for code, tw in weights.items():
            cw = p_state.positions[code].weight if code in p_state.positions else 0.0
            rel = abs(cw - tw) / tw if tw > 0 else 0.0
            max_rel_drift = max(max_rel_drift, rel)
        if not extra_held and max_rel_drift <= threshold and cash_from_missing <= 1e-12:
            obs = _build_obs_frame(meta_by_code, weights, score_label=max_rel_drift)
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=obs,
                status="NO_REBALANCE",
                reason_codes=("DRIFT_WITHIN_BAND",),
            )
    rows = _build_target_rows(meta_by_code, weights)
    return make_target_portfolio(
        request,
        rows,
        observations=rows,
        rebalance_reason="static_drift_band",
        cash_target_weight=cash_w if cash_w > 1e-12 else None,
    )


def generate_vol_balance_intent(request: StrategyRequest) -> IntentBuildResult:
    """Winsorized log-return inverse-variance allocation with L1 drift threshold."""
    signal = request.runtime.signal_config
    vol_window = max(5, int(signal.get("vol_window", 40)))
    winsor_sigma = float(signal.get("winsorize_sigma", 3.0))
    l1_threshold = float(signal.get("l1_drift_threshold", 0.05))
    max_cash_hold = float(signal.get("max_cash_weight_for_hold", 0.01))
    min_variance_floor = max(1e-10, float(signal.get("min_variance_floor", 1e-8)))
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
    declared_total_budget = 0.0
    if isinstance(budgets_raw, Mapping) and budgets_raw:
        all_declared = {
            str(code): float(val)
            for code, val in budgets_raw.items()
            if math.isfinite(float(val)) and float(val) > 0.0
        }
        declared_total_budget = sum(all_declared.values())
        budgets = {code: val for code, val in all_declared.items() if code in meta_by_code}
    else:
        budgets = {code: 1.0 for code in sorted(meta_by_code)}
        declared_total_budget = sum(budgets.values())

    prices = request.data.history(sorted(budgets.keys()), fields=["close"])
    positive_vars: dict[str, float] = {}
    zero_vol_codes: list[str] = []
    for code in sorted(budgets):
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        series = pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float).tail(vol_window)
        if len(series) < vol_window:
            continue
        arr = series.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        log_ret = pd.Series(np.diff(np.log(arr)))
        if len(log_ret) < 2 or not np.all(np.isfinite(log_ret)):
            continue
        mu = float(log_ret.mean())
        sd = float(log_ret.std(ddof=1))
        if not np.isfinite(sd) or sd <= 1e-12:
            zero_vol_codes.append(code)
            continue
        clipped = log_ret.clip(mu - winsor_sigma * sd, mu + winsor_sigma * sd)
        var = float(clipped.var(ddof=1))
        if np.isfinite(var) and var > 1e-15:
            positive_vars[code] = max(var, min_variance_floor)
        else:
            zero_vol_codes.append(code)

    # Zero-volatility guard: assign median positive variance (or 1e-6) instead of 1/1e-10 explosion.
    fallback_var = (
        max(float(np.median(list(positive_vars.values()))), min_variance_floor)
        if positive_vars
        else max(1e-6, min_variance_floor)
    )
    raw_weights: dict[str, float] = {}
    for code, var in positive_vars.items():
        raw_weights[code] = budgets[code] / var
    for code in zero_vol_codes:
        raw_weights[code] = budgets[code] / fallback_var

    if not raw_weights:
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
                rebalance_reason="vol_balance_missing_to_cash",
                reason_codes=("INSUFFICIENT_VOL_HISTORY_TO_CASH",),
            )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_VOL_HISTORY",),
        )

    present_budget = sum(budgets[code] for code in raw_weights)
    missing_budget_cash = (
        max(0.0, 1.0 - present_budget / declared_total_budget)
        if declared_total_budget > 0.0 and isinstance(budgets_raw, Mapping) and budgets_raw
        else 0.0
    )
    risk_scale = max(0.0, 1.0 - missing_budget_cash)
    weights, cap_cash = cap_weights_with_cash(raw_weights, request.runtime.max_single_etf_weight)
    if missing_budget_cash > 1e-12:
        weights = {code: w * risk_scale for code, w in weights.items()}
        cash_w = max(0.0, 1.0 - sum(weights.values()))
    else:
        cash_w = cap_cash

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
        cash_cur = p_state.cash / max(p_state.nav, 1.0)
        if l1 <= l1_threshold and cash_cur <= max_cash_hold and missing_budget_cash <= 1e-12:
            obs = _build_obs_frame(meta_by_code, weights, score_label=l1)
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=obs,
                status="NO_REBALANCE",
                reason_codes=("L1_DRIFT_WITHIN_BAND",),
            )
    rows = _build_target_rows(meta_by_code, weights)
    return make_target_portfolio(
        request,
        rows,
        observations=rows,
        rebalance_reason="vol_balance_drift_band",
        cash_target_weight=cash_w if cash_w > 1e-12 else None,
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
    capped, _ = cap_weights_with_cash(weights, max_weight)
    return capped
