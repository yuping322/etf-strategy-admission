"""ETF trailing-return plus low-volatility rank rotation.

This is the explicit ``analysis_v2`` plain momentum baseline.  It is kept
separate from the JK2BT classic and R-squared variants because the signal
semantics, ranking horizon, and falsification question are different.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    cap_weights_with_cash,
    make_target_portfolio,
)


def _resolve_allocation_max_weight(request: StrategyRequest) -> float:
    signal = request.runtime.signal_config
    raw_cap = signal.get("allocation_max_weight")
    if raw_cap is None:
        alloc = signal.get("allocation")
        if isinstance(alloc, Mapping) and alloc.get("max_weight") is not None:
            raw_cap = alloc.get("max_weight")
    cap = float(raw_cap) if raw_cap is not None else 0.5
    runtime_cap = request.runtime.max_single_etf_weight
    if runtime_cap is not None:
        cap = min(cap, float(runtime_cap))
    if not np.isfinite(cap) or not (0.0 < cap <= 1.0):
        raise ValueError("allocation_max_weight must be in (0, 1]")
    return cap


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    lookback = int(signal.get("lookback_days", 20))
    volatility_window = int(signal.get("volatility_window", lookback))
    allocation_volatility_window = int(signal.get("allocation_volatility_window", 60))
    return_weight = float(signal.get("return_rank_weight", 0.7))
    low_vol_weight = float(signal.get("low_vol_rank_weight", 0.3))
    top_n = max(1, int(signal.get("top_n", 3)))
    rank_scope = str(signal.get("rank_scope", "sleeve"))
    if rank_scope not in {"all", "sleeve"}:
        raise ValueError("rank_scope must be all or sleeve")
    if lookback < 1 or volatility_window < 2 or allocation_volatility_window < 2:
        raise ValueError("lookback_days must be positive and volatility windows >= 2")
    if return_weight < 0 or low_vol_weight < 0 or return_weight + low_vol_weight <= 0:
        raise ValueError("momentum rank weights must be non-negative and non-zero")
    max_weight = _resolve_allocation_max_weight(request)
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = rank_momentum_return(
        prices,
        universe,
        lookback=lookback,
        volatility_window=volatility_window,
        allocation_volatility_window=allocation_volatility_window,
        return_rank_weight=return_weight,
        low_vol_rank_weight=low_vol_weight,
        rank_scope=rank_scope,
    )
    cash_target: float | None = None
    if not ranked.empty:
        ranked = (
            ranked.sort_values(["score_raw", "security_code"], ascending=[False, True])
            .drop_duplicates("clone_group_id", keep="first")
            .head(top_n)
            .copy()
        )
        raw_weights = dict(
            zip(
                ranked["security_code"].astype(str),
                (1.0 / ranked["allocation_volatility"].clip(lower=1e-8)).astype(float),
                strict=True,
            )
        )
        capped, cash_w = cap_weights_with_cash(raw_weights, max_weight)
        ranked["target_weight"] = ranked["security_code"].astype(str).map(capped).fillna(0.0)
        ranked = ranked.loc[ranked["target_weight"] > 0].copy()
        cash_target = cash_w if cash_w > 0.0 else None
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="analysis_v2_momentum_return_rank",
        cash_target_weight=cash_target,
    )


def rank_momentum_return(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    *,
    lookback: int,
    volatility_window: int,
    allocation_volatility_window: int,
    return_rank_weight: float,
    low_vol_rank_weight: float,
    rank_scope: str = "sleeve",
) -> pd.DataFrame:
    """Return a deterministic cross-sectional score and inverse-vol inputs."""
    if lookback < 1 or volatility_window < 2 or allocation_volatility_window < 2:
        raise ValueError("invalid momentum-return windows")
    if prices.empty:
        return pd.DataFrame()
    # analysis_v2 computes inverse-volatility inputs from a date×symbol panel.
    # Explicit ffill() + pct_change(fill_method=None) preserves shared-calendar
    # alignment without triggering pandas FutureWarning.
    cleaned_prices = prices.assign(
        trade_date=pd.to_datetime(prices["trade_date"]),
        security_code=prices["security_code"].astype(str),
        close=pd.to_numeric(prices["close"], errors="coerce"),
    )
    cleaned_prices.loc[
        (~np.isfinite(cleaned_prices["close"])) | (cleaned_prices["close"] <= 0), "close"
    ] = np.nan
    price_panel = (
        cleaned_prices.pivot_table(
            index="trade_date", columns="security_code", values="close", aggfunc="last"
        )
        .sort_index()
    )
    allocation_returns_panel = (
        price_panel.ffill().pct_change(fill_method=None).tail(allocation_volatility_window)
    )
    rows: list[dict[str, object]] = []
    required = max(
        lookback + 1,
        volatility_window + 1,
        allocation_volatility_window + 1,
    )
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)
        if len(values) < required:
            continue
        window = values.tail(required).to_numpy(dtype=float)
        if (window <= 0).any() or not np.all(np.isfinite(window)):
            continue
        trailing_return = float(window[-1] / window[-(lookback + 1)] - 1.0)
        log_returns = np.diff(np.log(window[-(volatility_window + 1) :]))
        volatility = float(np.std(log_returns, ddof=1) * np.sqrt(252.0))
        if code not in allocation_returns_panel.columns:
            continue
        allocation_series = (
            allocation_returns_panel[code].replace([np.inf, -np.inf], np.nan).dropna()
        )
        if len(allocation_series) < 2:
            continue
        allocation_volatility = float(allocation_series.std())
        if not all(
            np.isfinite(value) for value in (trailing_return, volatility, allocation_volatility)
        ):
            continue
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "trailing_return": trailing_return,
                "volatility": max(volatility, 1e-8),
                "allocation_volatility": max(allocation_volatility, 1e-8),
            }
        )
    result = pd.DataFrame(rows)
    if result.empty:
        return result
    if rank_scope == "all":
        result["return_rank"] = result["trailing_return"].rank(pct=True, method="average")
        result["low_vol_rank"] = result["volatility"].rank(
            pct=True, method="average", ascending=False
        )
    elif rank_scope == "sleeve":
        result["return_rank"] = result.groupby("sleeve")["trailing_return"].rank(
            pct=True, method="average"
        )
        result["low_vol_rank"] = result.groupby("sleeve")["volatility"].rank(
            pct=True, method="average", ascending=False
        )
    else:
        raise ValueError("rank_scope must be all or sleeve")
    total_weight = return_rank_weight + low_vol_rank_weight
    result["score_raw"] = (
        return_rank_weight * result["return_rank"] + low_vol_rank_weight * result["low_vol_rank"]
    ) / total_weight
    return result.replace([np.inf, -np.inf], np.nan).dropna(subset=["score_raw"])


def _cap_and_normalize(weights: pd.Series, cap: float) -> pd.Series:
    if not 0 < cap <= 1:
        raise ValueError("allocation_max_weight must be in (0, 1]")
    mapping = {str(idx): float(val) for idx, val in weights.items()}
    capped, _ = cap_weights_with_cash(mapping, cap)
    if not capped:
        raise ValueError("inverse volatility weights must be positive")
    return pd.Series({idx: capped.get(str(idx), 0.0) for idx in weights.index}, dtype=float)
