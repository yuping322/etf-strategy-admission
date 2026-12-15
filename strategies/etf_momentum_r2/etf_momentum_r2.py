"""ETF momentum weighted by log-price regression R-squared."""

from __future__ import annotations

from math import isfinite

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    if signal.get("implementation") == "wls_r2_v1":
        return generate_wls_intent(request)
    if signal.get("implementation") == "jk2bt_r2_v1":
        return generate_jk2bt_intent(request)
    lookback = int(signal.get("lookback_days", 20))
    top_n = max(1, int(signal.get("top_n", 3)))
    if lookback < 2:
        raise ValueError("lookback_days must be at least 2")
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_rank(prices, universe, lookback)
    cash_w: float | None = None
    if not ranked.empty:
        ranked = ranked[ranked["score_raw"] > 0].nlargest(top_n, "score_raw").copy()
        cap = request.runtime.max_single_etf_weight
        if not ranked.empty and cap is not None and 1.0 / len(ranked) > float(cap) + 1e-9:
            ranked["target_weight"] = float(cap)
            cash_w = max(0.0, 1.0 - float(cap) * len(ranked))
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="signal",
        cash_target_weight=cash_w,
    )


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Use JK2BT's annualized-return times log-price R² score."""
    signal = request.runtime.signal_config
    lookback = int(signal.get("lookback_days", 34))
    top_n = max(1, int(signal.get("top_n", 3)))
    annualization = float(signal.get("annualization_sessions", 250))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_jk2bt_rank(prices, universe, lookback, annualization)
    cash_w: float | None = None
    if not ranked.empty:
        ranked = ranked[ranked["score_raw"] > 0].nlargest(top_n, "score_raw").copy()
        cap = request.runtime.max_single_etf_weight
        if not ranked.empty and cap is not None and 1.0 / len(ranked) > float(cap) + 1e-9:
            ranked["target_weight"] = float(cap)
            cash_w = max(0.0, 1.0 - float(cap) * len(ranked))
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="jk2bt_r2_rank",
        cash_target_weight=cash_w,
    )


def get_jk2bt_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
    annualization_sessions: float,
) -> pd.DataFrame:
    if lookback < 2 or annualization_sessions <= 0:
        raise ValueError("JK2BT R2 parameters are invalid")
    rows: list[dict[str, object]] = []
    x = np.arange(lookback, dtype=float)
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            prices.loc[prices["security_code"].astype(str).eq(code), "close"]
            .dropna()
            .tail(lookback)
            .astype(float)
        )
        if len(values) < lookback or (values <= 0).any():
            continue
        log_values = np.log(values.to_numpy())
        slope, intercept = np.polyfit(x, log_values, 1)
        fitted = slope * x + intercept
        total = float(np.sum((log_values - log_values.mean()) ** 2))
        r2 = max(0.0, 1.0 - float(np.sum((log_values - fitted) ** 2)) / total) if total else 0.0
        annualized_return = float(np.exp(slope * annualization_sessions) - 1.0)
        score = annualized_return * r2
        if np.isfinite(score):
            rows.append(
                {
                    "security_code": code,
                    "sleeve": meta["sleeve"],
                    "tracking_index_id": meta["tracking_index_id"],
                    "clone_group_id": meta["clone_group_id"],
                    "score_raw": score,
                    "r2": r2,
                    "annualized_return": annualized_return,
                }
            )
    return pd.DataFrame(rows)


def get_rank(prices: pd.DataFrame, universe: pd.DataFrame, lookback: int) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            prices.loc[prices["security_code"].astype(str).eq(code), "close"]
            .dropna()
            .tail(lookback)
        )
        if len(values) < lookback:
            continue
        window = values.astype(float).to_numpy()
        if (window <= 0).any():
            continue
        x = np.arange(lookback, dtype=float)
        log_y = np.log(window)
        slope, intercept = np.polyfit(x, log_y, 1)
        fitted = slope * x + intercept
        total = float(np.sum((log_y - log_y.mean()) ** 2))
        r2 = 1.0 - float(np.sum((log_y - fitted) ** 2)) / total if total > 0 else 0.0
        trailing_return = float(window[-1] / window[0] - 1.0)
        score = trailing_return * max(r2, 0.0)
        if isfinite(score):
            rows.append(
                {
                    "security_code": code,
                    "sleeve": meta["sleeve"],
                    "tracking_index_id": meta["tracking_index_id"],
                    "clone_group_id": meta["clone_group_id"],
                    "score_raw": score,
                    "r2": r2,
                    "trailing_return": trailing_return,
                }
            )
    return pd.DataFrame(rows)


def generate_wls_intent(request: StrategyRequest) -> IntentBuildResult:
    """Linear-weighted WLS log-price R² momentum with optional multi-horizon ensemble,
    hysteresis buffer, minimum holding sessions, and defensive bond/cash anchor."""
    signal = request.runtime.signal_config
    raw_windows = signal.get("lookback_windows")
    if isinstance(raw_windows, list) and raw_windows:
        lookbacks = [max(5, int(w)) for w in raw_windows]
    else:
        lookbacks = [max(5, int(signal.get("lookback_days", 25)))]
    top_n = max(1, int(signal.get("top_n", 1)))
    annualization = float(signal.get("annualization_sessions", 250.0))
    weight_start = float(signal.get("weight_start", 1.0))
    weight_end = float(signal.get("weight_end", 2.0))
    min_score = float(signal.get("min_score", 0.0))
    skip_if_same = bool(signal.get("skip_if_same_holding", True))
    min_hold_sessions = max(0, int(signal.get("min_hold_sessions", 0)))
    switch_buffer_ratio = max(0.0, float(signal.get("switch_buffer_ratio", 0.0)))
    safe_bond_code = str(signal["safe_bond_code"]).strip() if signal.get("safe_bond_code") else None
    safe_cash_code = str(signal["safe_cash_code"]).strip() if signal.get("safe_cash_code") else None
    safe_bond_lookback = max(5, int(signal.get("safe_bond_lookback", 60)))

    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    safe_codes = {c for c in (safe_bond_code, safe_cash_code) if c}
    risk_universe = (
        universe.loc[~universe["security_code"].astype(str).isin(safe_codes)].copy()
        if safe_codes
        else universe
    )

    # Stateless min holding period gate using PortfolioStateView
    p_state = request.portfolio_state
    held_positions = (
        {code: pos for code, pos in p_state.positions.items() if pos.shares > 0}
        if p_state is not None and p_state.positions
        else {}
    )
    held_codes = sorted(held_positions)
    if min_hold_sessions > 0 and held_positions:
        min_held_age = min(int(pos.holding_sessions) for pos in held_positions.values())
        if min_held_age < min_hold_sessions:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=pd.DataFrame(),
                status="NO_REBALANCE",
                reason_codes=("MIN_HOLD_SESSIONS_ACTIVE",),
            )

    if len(lookbacks) == 1:
        ranked_all = get_wls_rank(
            prices,
            risk_universe,
            lookback=lookbacks[0],
            annualization_sessions=annualization,
            weight_start=weight_start,
            weight_end=weight_end,
        )
    else:
        frames = [
            get_wls_rank(
                prices,
                risk_universe,
                lookback=lb,
                annualization_sessions=annualization,
                weight_start=weight_start,
                weight_end=weight_end,
            )
            for lb in lookbacks
        ]
        non_empty = [f for f in frames if not f.empty]
        if not non_empty:
            ranked_all = pd.DataFrame()
        else:
            combined = pd.concat(non_empty, ignore_index=True)
            counts = combined.groupby("security_code")["score_raw"].count()
            valid_codes = set(counts[counts == len(lookbacks)].index)
            if not valid_codes:
                ranked_all = pd.DataFrame()
            else:
                sub = combined[combined["security_code"].isin(valid_codes)]
                ranked_all = (
                    sub.groupby(
                        ["security_code", "sleeve", "tracking_index_id", "clone_group_id"],
                        as_index=False,
                    )
                    .agg(
                        score_raw=("score_raw", "mean"),
                        r2=("r2", "mean"),
                        annualized_return=("annualized_return", "mean"),
                    )
                )

    if ranked_all.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_WLS_HISTORY",),
        )

    positive = ranked_all.loc[ranked_all["score_raw"] > min_score].sort_values(
        "score_raw", ascending=False
    )
    if positive.empty:
        # Route to safe-haven anchor if configured and present in universe
        anchor_code: str | None = None
        if safe_bond_code and safe_bond_code in meta_by_code:
            bond_u = universe.loc[universe["security_code"].astype(str).eq(safe_bond_code)]
            bond_rank = get_wls_rank(
                prices,
                bond_u,
                lookback=safe_bond_lookback,
                annualization_sessions=annualization,
                weight_start=weight_start,
                weight_end=weight_end,
            )
            if not bond_rank.empty and float(bond_rank.iloc[0]["score_raw"]) > 0.0:
                anchor_code = safe_bond_code
        if anchor_code is None and safe_cash_code and safe_cash_code in meta_by_code:
            anchor_code = safe_cash_code

        if anchor_code is not None:
            if skip_if_same and held_codes == [anchor_code]:
                return make_target_portfolio(
                    request,
                    pd.DataFrame(),
                    observations=ranked_all,
                    status="NO_REBALANCE",
                    reason_codes=("ALREADY_IN_SAFE_ANCHOR",),
                )
            meta = meta_by_code[anchor_code]
            cap = float(request.runtime.max_single_etf_weight)
            anchor_weight = min(1.0, cap) if cap > 0 else 1.0
            cash_target = max(0.0, 1.0 - anchor_weight) if anchor_weight < 1.0 - 1e-9 else None
            anchor_df = pd.DataFrame(
                [
                    {
                        "security_code": anchor_code,
                        "sleeve": meta["sleeve"],
                        "tracking_index_id": meta["tracking_index_id"],
                        "clone_group_id": meta["clone_group_id"],
                        "score_raw": 0.0,
                        "target_weight": anchor_weight,
                    }
                ]
            )
            return make_target_portfolio(
                request,
                anchor_df,
                observations=ranked_all,
                rebalance_reason="wls_r2_safe_anchor",
                reason_codes=("ALL_SCORES_BELOW_THRESHOLD_SAFE_ANCHOR",),
                cash_target_weight=cash_target,
            )

        if not held_codes:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=ranked_all,
                status="NO_REBALANCE",
                reason_codes=("ALL_SCORES_BELOW_THRESHOLD_ALREADY_CASH",),
            )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=ranked_all,
            status="READY",
            rebalance_reason="wls_r2_clear_to_cash",
            reason_codes=("ALL_SCORES_BELOW_THRESHOLD",),
        )

    # Hysteresis buffer for top_n == 1
    if switch_buffer_ratio > 0.0 and top_n == 1 and len(held_codes) == 1:
        c0 = held_codes[0]
        pos_map = dict(zip(positive["security_code"].astype(str), positive["score_raw"].astype(float)))
        best_code = str(positive.iloc[0]["security_code"])
        best_score = float(positive.iloc[0]["score_raw"])
        if c0 in pos_map:
            held_score = pos_map[c0]
            threshold_score = (
                held_score * (1.0 + switch_buffer_ratio)
                if held_score >= 0.0
                else held_score * (1.0 - switch_buffer_ratio)
            )
            if best_score <= threshold_score:
                return make_target_portfolio(
                    request,
                    pd.DataFrame(),
                    observations=ranked_all,
                    status="NO_REBALANCE",
                    reason_codes=("WITHIN_SWITCH_BUFFER",),
                )

    selected_df = positive.head(top_n).copy()
    selected_codes = sorted(selected_df["security_code"].astype(str).tolist())
    if skip_if_same and top_n == 1 and held_codes == selected_codes:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=ranked_all,
            status="NO_REBALANCE",
            reason_codes=("SAME_TOP1_HOLDING",),
        )

    return make_target_portfolio(
        request,
        selected_df,
        observations=ranked_all,
        rebalance_reason="wls_r2_rank",
    )


def get_wls_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    *,
    lookback: int,
    annualization_sessions: float,
    weight_start: float = 1.0,
    weight_end: float = 2.0,
) -> pd.DataFrame:
    if lookback < 5 or annualization_sessions <= 0:
        raise ValueError("WLS R2 parameters are invalid")
    rows: list[dict[str, object]] = []
    x = np.arange(lookback, dtype=float)
    w = np.linspace(weight_start, weight_end, lookback, dtype=float)
    sw = np.sqrt(w)
    w_sum = float(np.sum(w))
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        values = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .tail(lookback)
            .astype(float)
        )
        if len(values) < lookback:
            continue
        arr = values.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        log_y = np.log(arr)
        slope, intercept = np.polyfit(x, log_y, 1, w=sw)
        y_hat = slope * x + intercept
        y_bar = float(np.sum(w * log_y) / w_sum)
        ss_res = float(np.sum(w * (log_y - y_hat) ** 2))
        ss_tot = float(np.sum(w * (log_y - y_bar) ** 2))
        r2 = 0.0 if ss_tot <= 1e-15 else max(0.0, 1.0 - ss_res / ss_tot)
        annualized_return = float(np.exp(slope * annualization_sessions) - 1.0)
        score = annualized_return * r2
        if isfinite(score):
            rows.append(
                {
                    "security_code": code,
                    "sleeve": meta["sleeve"],
                    "tracking_index_id": meta["tracking_index_id"],
                    "clone_group_id": meta["clone_group_id"],
                    "score_raw": score,
                    "r2": r2,
                    "annualized_return": annualized_return,
                }
            )
    return pd.DataFrame(rows)
