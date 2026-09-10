"""Momentum selection with inverse-volatility allocation."""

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
    if signal.get("implementation") == "jk2bt_epo_v1":
        return generate_jk2bt_intent(request)
    lookback = int(signal.get("lookback_days", 60))
    top_n = max(2, int(signal.get("top_n", 4)))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    candidates, histories = get_rank(prices, universe, lookback)
    if len(candidates) < 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=candidates,
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_CANDIDATES",),
        )
    ranked = candidates.nlargest(top_n, "score_raw").copy()
    codes = ranked["security_code"].tolist()
    returns = pd.concat({code: histories[code] for code in codes}, axis=1).dropna()
    if returns.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=candidates,
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_ALIGNED_RETURNS",),
        )
    risk = np.sqrt(np.clip(np.diag(returns.cov().to_numpy(dtype=float)), 1e-12, None))
    weights = cap_weights(
        inverse_volatility(dict(zip(codes, risk, strict=True))),
        request.runtime.max_single_etf_weight,
    )
    ranked["target_weight"] = ranked["security_code"].map(weights)
    return make_target_portfolio(
        request, ranked, observations=candidates, rebalance_reason="signal"
    )


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Reproduce the source's anchored EPO allocation after momentum ranking."""
    signal = request.runtime.signal_config
    lookback = int(signal.get("lookback_days", 34))
    covariance_window = int(signal.get("covariance_window", 1200))
    top_n = max(2, int(signal.get("top_n", 3)))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    candidates, _ = get_rank(prices, universe, lookback)
    if len(candidates) < 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=candidates,
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_CANDIDATES",),
        )
    ranked = candidates[candidates["score_raw"] > 0].nlargest(top_n, "score_raw").copy()
    if len(ranked) < 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=candidates,
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_POSITIVE_MOMENTUM",),
        )
    codes = ranked["security_code"].astype(str).tolist()
    close = prices.loc[prices["security_code"].astype(str).isin(codes)].pivot(
        index="trade_date", columns="security_code", values="close"
    )
    returns = close.sort_index().tail(covariance_window).pct_change().dropna()
    if len(returns) < 2 or returns.shape[1] < 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=candidates,
            status="NO_SIGNAL",
            reason_codes=("EPO_COVARIANCE_HISTORY_INSUFFICIENT",),
        )
    weights = epo_anchored_weights(
        returns,
        lambda_=float(signal.get("epo_lambda", 10.0)),
        anchor_weight=float(signal.get("epo_anchor_weight", 0.2)),
    )
    weights = cap_weights(weights, request.runtime.max_single_etf_weight)
    ranked["target_weight"] = ranked["security_code"].map(weights).fillna(0.0)
    ranked = ranked.loc[ranked["target_weight"] > 0].copy()
    return make_target_portfolio(
        request,
        ranked,
        observations=candidates,
        rebalance_reason="jk2bt_epo_anchored",
    )


def epo_anchored_weights(
    returns: pd.DataFrame,
    *,
    lambda_: float,
    anchor_weight: float,
) -> dict[str, float]:
    """Stable implementation of the anchored EPO equations used by JK2BT."""
    if lambda_ <= 0 or not 0 <= anchor_weight <= 1:
        raise ValueError("invalid EPO lambda or anchor weight")
    clean = returns.astype(float).replace([np.inf, -np.inf], np.nan).dropna()
    if clean.shape[0] < 2 or clean.shape[1] < 2:
        return {}
    names = list(clean.columns)
    covariance = clean.cov().to_numpy(dtype=float)
    correlation = clean.corr().to_numpy(dtype=float)
    n = len(names)
    identity = np.eye(n)
    diagonal = np.diag(np.diag(covariance))
    std = np.diag(np.sqrt(np.clip(np.diag(diagonal), 1e-12, None)))
    shrunk_cor = (1.0 - anchor_weight) * correlation + anchor_weight * identity
    covariance_tilde = std @ shrunk_cor @ std
    inverse = np.linalg.pinv(covariance_tilde, rcond=1e-10)
    signal = clean.mean().to_numpy(dtype=float)
    variances = np.clip(np.diag(covariance), 1e-12, None)
    anchor = (1.0 / variances) / np.sum(1.0 / variances)
    denominator = float(np.sqrt(max(signal @ inverse @ covariance_tilde @ inverse @ signal, 1e-12)))
    numerator = float(np.sqrt(max(anchor @ covariance_tilde @ anchor, 1e-12)))
    gamma = numerator / denominator
    raw = inverse @ ((1.0 - anchor_weight) * gamma * signal + anchor_weight * diagonal @ anchor)
    raw = np.clip(raw, 0.0, None)
    total = float(raw.sum())
    if total <= 0:
        return {name: float(weight) for name, weight in zip(names, anchor, strict=True)}
    return {name: float(weight / total) for name, weight in zip(names, raw, strict=True)}


def get_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
) -> tuple[pd.DataFrame, dict[str, pd.Series]]:
    rows: list[dict[str, object]] = []
    histories: dict[str, pd.Series] = {}
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        hist = prices.loc[prices["security_code"].astype(str).eq(code)].tail(lookback)
        values = hist["close"].dropna()
        if len(values) < lookback or float(values.iloc[0]) <= 0:
            continue
        histories[code] = (
            hist.assign(trade_date=pd.to_datetime(hist["trade_date"]))
            .set_index("trade_date")["close"]
            .pct_change()
            .dropna()
        )
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(values.iloc[-1] / values.iloc[0] - 1.0),
            }
        )
    return pd.DataFrame(rows), histories


def inverse_volatility(values: dict[str, float]) -> dict[str, float]:
    clean = {key: max(float(value), 1e-12) for key, value in values.items()}
    inverse = {key: 1.0 / value for key, value in clean.items()}
    total = sum(inverse.values())
    return {key: value / total for key, value in inverse.items()} if total else {}


def cap_weights(weights: dict[str, float], max_weight: float | None) -> dict[str, float]:
    clean = {key: max(float(value), 0.0) for key, value in weights.items()}
    total = sum(clean.values())
    if total <= 0:
        return {}
    clean = {key: value / total for key, value in clean.items()}
    if max_weight is None:
        return clean
    cap = float(max_weight)
    if not 0 < cap <= 1:
        raise ValueError("max_single_etf_weight must be in (0,1]")
    for _ in range(len(clean) + 1):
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
            increment = excess / len(under)
            for key in under:
                clean[key] += increment
        else:
            for key in under:
                clean[key] += excess * clean[key] / base
    total = sum(clean.values())
    return {key: value / total for key, value in clean.items()}
