"""Cross-sectional Low-Volatility + Anti-Lottery MAX3 Defensive Quality ETF Selection."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _has_valid_price(prices: pd.DataFrame, code: str) -> bool:
    """Return True if ``code`` has at least one finite positive close in ``prices``."""
    if prices.empty or "security_code" not in prices.columns or "close" not in prices.columns:
        return False
    closes = pd.to_numeric(
        prices.loc[prices["security_code"].astype(str).eq(code), "close"],
        errors="coerce",
    ).to_numpy(dtype=float)
    return bool(len(closes) > 0 and (np.isfinite(closes) & (closes > 0.0)).any())


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Select top-K steady uptrending ETFs by composite Low-Vol + Anti-Lottery MAX3 rank."""
    signal = request.runtime.signal_config
    vol_window = max(15, int(signal.get("vol_window", 60)))
    trend_ma_window = max(20, int(signal.get("trend_ma_window", 120)))
    mom_window = max(15, int(signal.get("mom_window", 60)))
    max_k_days = max(1, int(signal.get("max_lottery_days", 3)))
    top_n = max(1, int(signal.get("top_n", 4)))
    equity_budget = float(signal.get("equity_budget", 0.50))
    gold_weight = float(signal.get("gold_weight", 0.15))
    gold_code = str(signal.get("gold_security_code", "518880.SH")).strip()
    defensive_code = str(signal.get("defensive_security_code", "511010.SH")).strip()
    excluded = {
        str(c).strip()
        for c in signal.get(
            "exclude_from_selection",
            ["511010.SH", "511260.SH", "511880.SH", "518800.SH", "518880.SH"],
        )
    }
    if defensive_code:
        excluded.add(defensive_code)
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.40))
    )
    max_sleeve = (
        float(request.runtime.max_sleeve_weight)
        if getattr(request.runtime, "max_sleeve_weight", None) is not None
        else 1.0
    )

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
    codes = sorted(meta_by_code)
    prices = request.data.history(codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_LOWVOL_HISTORY",),
        )

    min_bars = max(vol_window + 1, trend_ma_window, mom_window + 1)
    obs_rows: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    valid_count = 0

    for code in codes:
        if code in excluded:
            continue
        series = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
        )
        closes = series.to_numpy(dtype=float)
        if len(closes) < min_bars or not np.isfinite(closes).all() or (closes <= 0.0).any():
            continue
        rets = np.diff(closes[-(vol_window + 1) :]) / closes[-(vol_window + 1) : -1]
        ann_vol = float(np.std(rets, ddof=1) * math.sqrt(243.0))
        if not math.isfinite(ann_vol) or ann_vol <= 1e-6:
            continue
        valid_count += 1
        # Anti-lottery MAX factor (Bali-Cakici-Whitelaw): mean of top-K single-day returns
        k_eff = min(max_k_days, len(rets))
        max_lottery = float(np.mean(np.sort(rets)[-k_eff:]))
        ret_mom = float(closes[-1] / closes[-(mom_window + 1)] - 1.0)
        ma_val = float(np.mean(closes[-trend_ma_window:]))
        is_uptrend = (ret_mom > 0.0) and (float(closes[-1]) > ma_val)

        meta = meta_by_code[code]
        row = {
            "security_code": code,
            "sleeve": meta["sleeve"],
            "tracking_index_id": meta["tracking_index_id"],
            "clone_group_id": meta["clone_group_id"],
            "ann_vol": ann_vol,
            "max_lottery": max_lottery,
            "ret_mom": ret_mom,
            "is_uptrend": bool(is_uptrend),
            "score_raw": -ann_vol,
        }
        obs_rows.append(row)
        if is_uptrend:
            eligible.append(row)

    if valid_count == 0:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_LOWVOL_HISTORY",),
        )

    final_weights: dict[str, float] = {}
    if eligible:
        edf = pd.DataFrame(eligible)
        rk_vol = edf["ann_vol"].rank(ascending=True, method="average")
        rk_max = edf["max_lottery"].rank(ascending=True, method="average")
        edf["comp_rank"] = 0.5 * (rk_vol + rk_max)
        edf = edf.sort_values(["comp_rank", "security_code"], ascending=[True, True])
        picks = edf.head(top_n)["security_code"].tolist()
        each = min(equity_budget / len(picks), max_single)
        for code in picks:
            final_weights[str(code)] = each

    if gold_weight > 1e-12 and gold_code in meta_by_code and _has_valid_price(prices, gold_code):
        final_weights[gold_code] = min(gold_weight, max_single)

    if max_sleeve < 1.0 - 1e-12 and final_weights:
        by_sleeve: dict[str, list[str]] = {}
        for code in final_weights:
            by_sleeve.setdefault(str(meta_by_code[code]["sleeve"]), []).append(code)
        for sleeve_codes in by_sleeve.values():
            s_sum = sum(final_weights[c] for c in sleeve_codes)
            if s_sum > max_sleeve + 1e-12:
                scale = max_sleeve / s_sum
                for code in sleeve_codes:
                    final_weights[code] *= scale

    used = sum(final_weights.values())
    idle = max(0.0, 1.0 - used)
    if idle > 1e-12 and defensive_code in meta_by_code and _has_valid_price(prices, defensive_code):
        def_sleeve = str(meta_by_code[defensive_code]["sleeve"])
        def_sleeve_used = sum(
            w for c, w in final_weights.items() if str(meta_by_code[c]["sleeve"]) == def_sleeve
        )
        room = min(
            max(0.0, max_single - final_weights.get(defensive_code, 0.0)),
            max(0.0, max_sleeve - def_sleeve_used),
        )
        def_w = min(idle, room)
        if def_w > 1e-12:
            final_weights[defensive_code] = final_weights.get(defensive_code, 0.0) + def_w

    obs_by_code = {str(r["security_code"]): r for r in obs_rows}
    target_rows: list[dict[str, Any]] = []
    for code, weight in sorted(final_weights.items()):
        if weight <= 1e-12:
            continue
        meta = meta_by_code[code]
        obs = obs_by_code.get(code, {})
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(obs.get("score_raw", 0.0)),
                "ann_vol": float(obs.get("ann_vol", 0.0)),
                "target_weight": float(weight),
            }
        )

    invested = sum(float(r["target_weight"]) for r in target_rows)
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="lowvol_max_quality_monthly",
        cash_target_weight=cash_target,
    )
