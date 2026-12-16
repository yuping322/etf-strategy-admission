"""Classic ETF momentum strategy.

The module intentionally follows the function-oriented shape of the source
research scripts.  Execution, costs and lifecycle decisions remain in core.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _top_deterministic(frame: pd.DataFrame, top_n: int) -> pd.DataFrame:
    if frame.empty:
        return frame
    return (
        frame.sort_values(["score_raw", "security_code"], ascending=[False, True])
        .head(top_n)
        .copy()
    )


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    if signal.get("implementation") == "jk2bt_classic_v1":
        return generate_jk2bt_intent(request)
    lookback = int(signal.get("lookback_days", signal.get("window", 20)))
    top_n = max(1, int(signal.get("top_n", 3)))
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked = get_rank(prices, universe, lookback)
    if not ranked.empty:
        ranked = _top_deterministic(ranked[ranked["score_raw"] > 0], top_n)
    return make_target_portfolio(request, ranked, observations=ranked, rebalance_reason="signal")


def generate_jk2bt_intent(request: StrategyRequest) -> IntentBuildResult:
    """Reproduce the daily rank/entry/exit rule from JK2BT script 81.

    Uses the latest available close against the ``reference_average_days``
    window ending ``lookback_days`` sessions earlier, with entry/exit
    hysteresis controlled by ``entry_threshold`` and ``exit_threshold``.
    """
    signal = request.runtime.signal_config
    lookback = int(signal.get("lookback_days", 21))
    reference_days = int(signal.get("reference_average_days", 3))
    top_n = max(1, int(signal.get("top_n", 1)))
    entry_threshold = float(signal.get("entry_threshold", 0.001))
    exit_threshold = float(signal.get("exit_threshold", -0.001))
    if exit_threshold > entry_threshold:
        raise ValueError("exit_threshold must be <= entry_threshold")
    universe = request.data.universe()
    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    ranked_all = get_jk2bt_rank(prices, universe, lookback, reference_days)
    if ranked_all.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=ranked_all,
            rebalance_reason="jk2bt_rank",
            status="NO_SIGNAL",
            reason_codes=("CLASSIC_HISTORY_INSUFFICIENT",),
        )

    entered = _top_deterministic(ranked_all[ranked_all["score_raw"] > entry_threshold], top_n)
    if not entered.empty:
        return make_target_portfolio(
            request,
            entered,
            observations=ranked_all,
            rebalance_reason="jk2bt_rank",
        )

    p_state = request.portfolio_state
    held_codes = (
        sorted(code for code, pos in p_state.positions.items() if pos.shares > 0)
        if p_state is not None and p_state.positions
        else []
    )
    if held_codes:
        score_map = dict(
            zip(
                ranked_all["security_code"].astype(str),
                ranked_all["score_raw"].astype(float),
                strict=True,
            )
        )
        still_above_exit = [
            code for code in held_codes if code in score_map and score_map[code] > exit_threshold
        ]
        if len(still_above_exit) == len(held_codes):
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=ranked_all,
                rebalance_reason="jk2bt_hysteresis_hold",
                status="NO_REBALANCE",
                reason_codes=("WITHIN_EXIT_HYSTERESIS_BAND",),
            )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=ranked_all,
            rebalance_reason="jk2bt_exit_to_cash",
            status="READY",
            cash_target_weight=1.0,
            reason_codes=("BELOW_EXIT_THRESHOLD",),
            warnings=(f"jk2bt_exit_threshold={exit_threshold}",),
        )

    return make_target_portfolio(
        request,
        pd.DataFrame(),
        observations=ranked_all,
        rebalance_reason="jk2bt_rank",
        status="NO_SIGNAL",
        reason_codes=("BELOW_ENTRY_THRESHOLD",),
        warnings=(f"jk2bt_exit_threshold={exit_threshold}",),
    )


def get_jk2bt_rank(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    lookback: int,
    reference_days: int,
) -> pd.DataFrame:
    if lookback < 1 or reference_days < 1:
        raise ValueError("JK2BT lookback and reference_average_days must be positive")
    rows: list[dict[str, object]] = []
    required = lookback + reference_days
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)
        if len(values) < required:
            continue
        arr = values.tail(required).to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        reference = float(np.mean(arr[:reference_days]))
        if not np.isfinite(reference) or reference <= 0:
            continue
        score = float(arr[-1] / reference - 1.0)
        if not np.isfinite(score):
            continue
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": score,
                "reference_price": reference,
            }
        )
    return pd.DataFrame(rows)


def get_rank(prices: pd.DataFrame, universe: pd.DataFrame, lookback: int) -> pd.DataFrame:
    if lookback < 2:
        return pd.DataFrame()
    rows: list[dict[str, object]] = []
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        values = pd.to_numeric(sub["close"], errors="coerce").dropna().tail(lookback)
        if len(values) < lookback:
            continue
        arr = values.to_numpy(dtype=float)
        if (arr <= 0).any() or not np.all(np.isfinite(arr)):
            continue
        score = float(arr[-1] / arr[0] - 1.0)
        if not np.isfinite(score):
            continue
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": score,
            }
        )
    return pd.DataFrame(rows)
