"""Momentum selection with inverse-volatility and shrinkage EPO allocation."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    if signal.get("implementation") == "epo_simple_v1" or signal.get("epo_method") == "simple":
        return generate_simple_epo_intent(request)
    if signal.get("implementation") == "jk2bt_epo_v1":
        return generate_jk2bt_intent(request)
    if signal.get("implementation") == "r2_epo_monthly_v2":
        return generate_r2_epo_monthly_v2_intent(request)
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
    ranked["target_weight"] = ranked["security_code"].map(weights).fillna(0.0)
    ranked = ranked.loc[ranked["target_weight"] > 0].copy()
    total_w = float(ranked["target_weight"].sum()) if not ranked.empty else 0.0
    cash_w = max(0.0, 1.0 - total_w) if total_w < 1.0 - 1e-9 else None
    return make_target_portfolio(
        request,
        ranked,
        observations=candidates,
        rebalance_reason="signal",
        cash_target_weight=cash_w,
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
    close = prices.loc[prices["security_code"].astype(str).isin(codes)].pivot_table(
        index="trade_date", columns="security_code", values="close", aggfunc="last"
    )
    returns = close.sort_index().tail(covariance_window).pct_change(fill_method=None).dropna()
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
    total_w = float(ranked["target_weight"].sum()) if not ranked.empty else 0.0
    cash_w = max(0.0, 1.0 - total_w) if total_w < 1.0 - 1e-9 else None
    return make_target_portfolio(
        request,
        ranked,
        observations=candidates,
        rebalance_reason="jk2bt_epo_anchored",
        cash_target_weight=cash_w,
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
    covariance = np.nan_to_num(clean.cov().to_numpy(dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
    correlation = np.nan_to_num(clean.corr().to_numpy(dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
    n = len(names)
    np.fill_diagonal(correlation, 1.0)
    identity = np.eye(n)
    variances = np.clip(np.diag(covariance), 1e-12, None)
    diagonal = np.diag(variances)
    std = np.diag(np.sqrt(variances))
    anchor = (1.0 / variances) / np.sum(1.0 / variances)
    shrunk_cor = (1.0 - anchor_weight) * correlation + anchor_weight * identity
    shrunk_cor = 0.5 * (shrunk_cor + shrunk_cor.T)
    covariance_tilde = std @ shrunk_cor @ std
    if not np.all(np.isfinite(covariance_tilde)):
        return {name: float(weight) for name, weight in zip(names, anchor, strict=True)}
    try:
        inverse = np.linalg.pinv(covariance_tilde, rcond=1e-10)
    except np.linalg.LinAlgError:
        return {name: float(weight) for name, weight in zip(names, anchor, strict=True)}
    if not np.all(np.isfinite(inverse)):
        return {name: float(weight) for name, weight in zip(names, anchor, strict=True)}
    signal = np.nan_to_num(clean.mean().to_numpy(dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
    denominator = float(np.sqrt(max(signal @ inverse @ covariance_tilde @ inverse @ signal, 1e-12)))
    numerator = float(np.sqrt(max(anchor @ covariance_tilde @ anchor, 1e-12)))
    gamma = numerator / denominator
    raw = inverse @ ((1.0 - anchor_weight) * gamma * signal + anchor_weight * diagonal @ anchor)
    raw = np.nan_to_num(raw, nan=0.0, posinf=0.0, neginf=0.0)
    raw = np.clip(raw, 0.0, None)
    total = float(raw.sum())
    if not np.isfinite(total) or total <= 0:
        return {name: float(weight) for name, weight in zip(names, anchor, strict=True)}
    return {name: float(weight / total) for name, weight in zip(names, raw, strict=True)}


def generate_simple_epo_intent(request: StrategyRequest) -> IntentBuildResult:
    """Pure shrinkage EPO over all eligible ETFs with pairwise covariance alignment."""
    signal = request.runtime.signal_config
    covariance_window = max(10, int(signal.get("covariance_window", 250)))
    shrinkage = float(signal.get("epo_shrinkage", 0.6))
    lambda_ = float(signal.get("epo_lambda", 10.0))
    signal_mode = str(signal.get("epo_signal", "inverse_variance")).strip().lower()
    cov_alignment = str(signal.get("cov_alignment", "pairwise")).strip().lower()
    momentum_window = max(10, int(signal.get("momentum_window", 120)))
    min_listing_days = max(0, int(signal.get("min_listing_days", 30)))
    min_valid_cov_days = max(10, int(signal.get("min_valid_cov_days", 60)))

    universe = request.data.universe()
    if universe.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("EMPTY_UNIVERSE",),
        )
    as_of = pd.Timestamp(request.context.as_of_date)
    eligible_meta: dict[str, pd.Series] = {}
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        listing_raw = meta.get("listing_date")
        if listing_raw is not None and pd.notna(listing_raw):
            listing_dt = pd.Timestamp(listing_raw)
            if (as_of - listing_dt).days < min_listing_days:
                continue
        eligible_meta[code] = meta
    if len(eligible_meta) < 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_LISTED_CANDIDATES",),
        )

    prices = request.data.history(sorted(eligible_meta), fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("NO_PRICE_HISTORY",),
        )
    close = prices.pivot_table(
        index="trade_date", columns="security_code", values="close", aggfunc="last"
    ).sort_index()
    mom_window_frame = close.tail(max(covariance_window, momentum_window) + 1)
    window = close.tail(covariance_window + 1)
    valid_codes = [
        str(col)
        for col in window.columns
        if str(col) in eligible_meta and int(window[col].dropna().shape[0]) >= min_valid_cov_days
    ]
    if len(valid_codes) < 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("EPO_COVARIANCE_HISTORY_INSUFFICIENT",),
        )
    raw_returns = window[valid_codes].pct_change(fill_method=None)
    if cov_alignment == "inner":
        returns = raw_returns.dropna(how="any")
        if len(returns) < 10:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=pd.DataFrame(),
                status="NO_REBALANCE",
                reason_codes=("EPO_ALIGNED_RETURNS_INSUFFICIENT",),
            )
    else:
        returns = raw_returns.dropna(how="all")
        if len(returns) < 10:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=pd.DataFrame(),
                status="NO_REBALANCE",
                reason_codes=("EPO_ALIGNED_RETURNS_INSUFFICIENT",),
            )

    mom_scores: dict[str, float] | None = None
    if signal_mode == "momentum_vol":
        mom_scores = {}
        for c in valid_codes:
            s = mom_window_frame[c].dropna().astype(float)
            if len(s) >= momentum_window + 1 and float(s.iloc[-(momentum_window + 1)]) > 0:
                mom_scores[c] = max(float(s.iloc[-1] / s.iloc[-(momentum_window + 1)] - 1.0), 0.0)
            else:
                mom_scores[c] = 0.0

    weights = epo_simple_weights(
        returns,
        shrinkage=shrinkage,
        lambda_=lambda_,
        signal_mode=signal_mode,
        pairwise=(cov_alignment != "inner"),
        min_periods=max(10, min_valid_cov_days // 2),
        momentum_scores=mom_scores,
    )
    weights = cap_weights(weights, request.runtime.max_single_etf_weight)
    rows: list[dict[str, Any]] = []
    for code, weight in sorted(weights.items()):
        if weight <= 1e-6:
            continue
        meta = eligible_meta[code]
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
    invested = sum(float(r["target_weight"]) for r in rows)
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-9 else None
    frame = pd.DataFrame(rows)
    return make_target_portfolio(
        request,
        frame,
        observations=frame,
        rebalance_reason="epo_simple_mom_vol"
        if signal_mode == "momentum_vol"
        else "epo_simple_250d",
        cash_target_weight=cash_target,
    )


def epo_simple_weights(
    returns: pd.DataFrame,
    *,
    shrinkage: float = 0.6,
    lambda_: float = 10.0,
    signal_mode: str = "inverse_variance",
    pairwise: bool = True,
    min_periods: int = 30,
    momentum_scores: dict[str, float] | None = None,
) -> dict[str, float]:
    """Simple shrinkage EPO weights with pairwise correlation and NaN guard."""
    if lambda_ <= 0 or not 0 <= shrinkage <= 1:
        raise ValueError("invalid EPO lambda or shrinkage")
    clean = returns.astype(float).replace([np.inf, -np.inf], np.nan)
    if not pairwise:
        clean = clean.dropna(how="any")
    else:
        clean = clean.dropna(how="all")
    cols = [str(c) for c in clean.columns]
    if not cols:
        return {}
    if len(cols) == 1:
        return {cols[0]: 1.0}
    if len(clean) < 10:
        return {c: 1.0 / len(cols) for c in cols}
    var = np.clip(clean.var(ddof=1).fillna(1e-4).to_numpy(dtype=float), 1e-12, None)
    std = np.sqrt(var)
    corr_df = clean.corr(min_periods=min_periods) if pairwise else clean.corr()
    corr = np.nan_to_num(corr_df.to_numpy(dtype=float), nan=0.0)
    np.fill_diagonal(corr, 1.0)
    shrunk_corr = (1.0 - shrinkage) * corr + shrinkage * np.eye(len(cols))
    shrunk_corr = 0.5 * (shrunk_corr + shrunk_corr.T)
    inv_var = (1.0 / var) / np.sum(1.0 / var)
    try:
        eigvals, eigvecs = np.linalg.eigh(shrunk_corr)
        eigvals = np.clip(eigvals, 1e-8, None)
        shrunk_corr = (eigvecs * eigvals) @ eigvecs.T
        cov_tilde = np.outer(std, std) * shrunk_corr
        inv_cov = np.linalg.pinv(cov_tilde, rcond=1e-10)
    except np.linalg.LinAlgError:
        return {c: float(v) for c, v in zip(cols, inv_var, strict=True) if float(v) > 1e-6}
    if signal_mode == "mean":
        sig = clean.mean().fillna(0.0).to_numpy(dtype=float)
    elif signal_mode == "momentum_vol" and momentum_scores is not None:
        mom_arr = np.array(
            [max(float(momentum_scores.get(c, 0.0)), 0.0) for c in cols], dtype=float
        )
        if float(np.sum(mom_arr)) > 1e-6:
            sig = mom_arr / std
            sig = sig / np.sum(sig)
        else:
            sig = inv_var
    else:
        sig = inv_var
    raw = np.clip((1.0 / lambda_) * (inv_cov @ sig), 0.0, None)
    if float(np.sum(raw)) <= 1e-12:
        raw = inv_var
    raw = raw / np.sum(raw)
    return {c: float(v) for c, v in zip(cols, raw, strict=True) if float(v) > 1e-6}


def get_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
) -> tuple[pd.DataFrame, dict[str, pd.Series]]:
    rows: list[dict[str, Any]] = []
    histories: dict[str, pd.Series] = {}
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        hist = prices.loc[prices["security_code"].astype(str).eq(code)].copy()
        hist["trade_date"] = pd.to_datetime(hist["trade_date"])
        hist = (
            hist.drop_duplicates(subset=["trade_date"], keep="last")
            .sort_values("trade_date")
            .tail(lookback)
        )
        values = hist["close"].dropna()
        if len(values) < lookback or float(values.iloc[0]) <= 0:
            continue
        histories[code] = (
            hist.set_index("trade_date")["close"].pct_change(fill_method=None).dropna()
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
        return {key: cap for key in clean}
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


def _r2_annualized_momentum(closes: np.ndarray) -> float | None:
    """Compute annualized log-linear return * R^2 (Strat02 momentum_score)."""
    n = len(closes)
    if n < 5 or not np.all(np.isfinite(closes)) or np.any(closes <= 0.0):
        return None
    y = np.log(closes)
    x = np.arange(n, dtype=float)
    x_dm = x - x.mean()
    y_dm = y - y.mean()
    x_ss = float(np.dot(x_dm, x_dm))
    y_ss = float(np.dot(y_dm, y_dm))
    if x_ss <= 1e-15 or y_ss <= 1e-15:
        return 0.0
    cov = float(np.dot(x_dm, y_dm))
    slope = cov / x_ss
    r2 = float(max(0.0, min(1.0, (cov * cov) / (x_ss * y_ss))))
    ann_ret = float(np.expm1(np.clip(slope * 250.0, -20.0, 20.0)))
    score = ann_ret * r2
    return float(score) if np.isfinite(score) else None


def generate_r2_epo_monthly_v2_intent(request: StrategyRequest) -> IntentBuildResult:
    """R^2-weighted momentum top-N + hardened pinv anchored EPO monthly allocation."""
    signal = request.runtime.signal_config
    lookback = max(5, int(signal.get("lookback_days", 25)))
    cov_window = max(20, int(signal.get("covariance_window", 120)))
    top_n = max(2, int(signal.get("top_n", 3)))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    rows: list[dict[str, Any]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        closes = pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)
        if len(closes) < lookback:
            continue
        score = _r2_annualized_momentum(closes.tail(lookback).to_numpy(dtype=float))
        if score is None:
            continue
        rows.append(
            {
                "security_code": code,
                "sleeve": str(meta["sleeve"]),
                "tracking_index_id": str(meta["tracking_index_id"]),
                "clone_group_id": str(meta["clone_group_id"]),
                "score_raw": score,
            }
        )
    candidates = pd.DataFrame(rows)
    if len(candidates) < 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=candidates,
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_CANDIDATES",),
        )
    ranked = (
        candidates.loc[candidates["score_raw"] > 0.0]
        .sort_values(["score_raw", "security_code"], ascending=[False, True])
        .head(top_n)
        .copy()
    )
    if len(ranked) < 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=candidates,
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_POSITIVE_MOMENTUM",),
        )
    codes = ranked["security_code"].astype(str).tolist()
    close_piv = prices.loc[prices["security_code"].astype(str).isin(codes)].pivot_table(
        index="trade_date", columns="security_code", values="close", aggfunc="last"
    )
    returns = close_piv.sort_index().tail(cov_window).pct_change(fill_method=None).dropna()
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
        anchor_weight=float(signal.get("epo_anchor_weight", 0.6)),
    )
    weights = cap_weights(weights, request.runtime.max_single_etf_weight)
    ranked["target_weight"] = ranked["security_code"].map(weights).fillna(0.0)
    ranked = ranked.loc[ranked["target_weight"] > 0.0].copy()
    total_w = float(ranked["target_weight"].sum()) if not ranked.empty else 0.0
    cash_w = max(0.0, 1.0 - total_w) if total_w < 1.0 - 1e-9 else None
    return make_target_portfolio(
        request,
        ranked,
        observations=candidates,
        rebalance_reason="r2_epo_monthly_v2",
        cash_target_weight=cash_w,
    )
