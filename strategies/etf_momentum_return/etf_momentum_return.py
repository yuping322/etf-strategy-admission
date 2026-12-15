"""ETF trailing-return plus low-volatility rank rotation.

This is the explicit ``analysis_v2`` plain momentum baseline.  It is kept
separate from the JK2BT classic and R-squared variants because the signal
semantics, ranking horizon, and falsification question are different.
"""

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
    cash_target_weight: float | None = None
    if not ranked.empty:
        ranked = (
            ranked.sort_values(["score_raw", "security_code"], ascending=[False, True])
            .drop_duplicates("clone_group_id", keep="first")
            .head(top_n)
        )
        if len(ranked) == 1:
            # A single selected risk asset cannot satisfy the source allocator's
            # 50% cap without an explicit cash row; fail closed to no-signal.
            ranked = ranked.iloc[0:0]
        else:
            raw_weights = 1.0 / ranked["allocation_volatility"].clip(lower=1e-8)
            ranked["target_weight"] = _cap_and_normalize(
                raw_weights, float(signal.get("allocation_max_weight", 0.5))
            )
            total_w = float(ranked["target_weight"].sum())
            if total_w < 1.0 - 1e-9:
                cash_target_weight = max(0.0, 1.0 - total_w)
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="analysis_v2_momentum_return_rank",
        cash_target_weight=cash_target_weight,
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
    # Preserve that calendar alignment and the pandas-version-pinned
    # pct_change convention on temporarily missing bars.
    price_panel = (
        prices.assign(
            trade_date=pd.to_datetime(prices["trade_date"]),
            security_code=prices["security_code"].astype(str),
        )
        .pivot_table(index="trade_date", columns="security_code", values="close", aggfunc="last")
        .sort_index()
    )
    allocation_returns_panel = price_panel.pct_change().tail(allocation_volatility_window)
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            prices.loc[prices["security_code"].astype(str).eq(code), "close"].dropna().astype(float)
        )
        required = max(
            lookback + 1,
            volatility_window + 1,
            allocation_volatility_window + 1,
        )
        if len(values) < required or (values <= 0).any():
            continue
        window = values.tail(required).to_numpy()
        trailing_return = float(window[-1] / window[-(lookback + 1)] - 1.0)
        log_returns = np.diff(np.log(window[-(volatility_window + 1) :]))
        volatility = float(np.std(log_returns, ddof=1) * np.sqrt(252.0))
        allocation_series = allocation_returns_panel[code].dropna()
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
    values = weights.astype(float).clip(lower=0.0)
    if values.empty or float(values.sum()) <= 0:
        raise ValueError("inverse volatility weights must be positive")
    values = values / float(values.sum())
    for _ in range(len(values) + 1):
        over = values > cap + 1e-12
        if not over.any():
            break
        excess = float((values[over] - cap).sum())
        values.loc[over] = cap
        free = ~over
        if not free.any():
            break
        free_total = float(values[free].sum())
        if free_total <= 0:
            values.loc[free] = excess / int(free.sum())
        else:
            values.loc[free] += excess * values[free] / free_total
    return values
