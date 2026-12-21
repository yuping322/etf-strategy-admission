"""QDII ETF lagged-NAV premium Z-score mean reversion with MA60 trend guard."""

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


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Select relatively discounted QDII ETFs in confirmed uptrends using T-2 lagged NAV."""
    signal = request.runtime.signal_config
    nav_lag = max(1, int(signal.get("nav_lag_sessions", 2)))
    nav_field = str(signal.get("nav_field", "nav"))
    z_window = max(15, int(signal.get("zscore_window", 60)))
    trend_window = max(10, int(signal.get("trend_ma_window", 60)))
    vol_window = max(10, int(signal.get("vol_window", 20)))
    z_entry = float(signal.get("z_entry_threshold", -0.5))
    max_raw_prem = float(signal.get("max_raw_premium", 0.015))
    max_abs_prem = float(signal.get("max_abs_premium", 0.25))
    top_n = max(1, int(signal.get("top_n", 3)))
    max_risky_total = float(signal.get("max_risky_exposure", 0.75))
    vol_floor = max(1e-4, float(signal.get("vol_floor", 0.08)))
    max_nav_staleness = max(1, int(signal.get("max_nav_staleness_sessions", 5)))
    defensive_code = str(signal.get("defensive_security_code", "511010.SH")).strip()
    raw_def_list = signal.get("defensive_security_codes", [defensive_code, "511880.SH"])
    defensive_codes = list(
        dict.fromkeys(str(c).strip() for c in raw_def_list if str(c).strip())
    )
    defensive_set = set(defensive_codes)
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.25))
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

    try:
        nav_df = request.data.dataset("etf_nav_iopv")
    except KeyError:
        nav_df = pd.DataFrame()
    if nav_df.empty or nav_field not in nav_df.columns:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("NAV_IOPV_UNAVAILABLE",),
        )

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    codes = sorted(meta_by_code)
    raw_prices = request.data.history(codes, fields=["close", "amount"], price_mode="raw")
    hfq_prices = request.data.history(codes, fields=["close"], price_mode="hfq")
    if raw_prices.empty or hfq_prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    min_bars = max(z_window + nav_lag, trend_window, vol_window + 1)
    obs_rows: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    stale_nav_skipped = False

    nav_clean = nav_df.copy()
    nav_clean["security_code"] = nav_clean["security_code"].astype(str)
    nav_clean["trade_date"] = pd.to_datetime(nav_clean["trade_date"])

    for code in codes:
        if code in defensive_set:
            continue
        px_raw = (
            raw_prices.loc[raw_prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .dropna(subset=["close"])
        )
        px_hfq = (
            hfq_prices.loc[hfq_prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .dropna(subset=["close"])
        )
        if len(px_raw) < min_bars or len(px_hfq) < min_bars:
            continue
        px_raw = px_raw.copy()
        px_raw["trade_date"] = pd.to_datetime(px_raw["trade_date"])

        nav_sub = (
            nav_clean.loc[nav_clean["security_code"].eq(code), ["trade_date", nav_field]]
            .dropna(subset=[nav_field])
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
        )
        if len(nav_sub) < z_window + nav_lag:
            continue

        merged = px_raw[["trade_date", "close"]].merge(nav_sub, on="trade_date", how="left")
        merged[nav_field] = merged[nav_field].astype(float)
        # Strict PIT NAV lag for cross-border QDII publication delay (raw close vs raw unit NAV)
        lagged_nav = pd.to_numeric(merged[nav_field], errors="coerce").shift(nav_lag)
        lagged_close = pd.to_numeric(merged["close"], errors="coerce").shift(nav_lag)
        valid_ratio = (
            np.isfinite(lagged_nav)
            & np.isfinite(lagged_close)
            & lagged_nav.gt(0.0)
            & lagged_close.gt(0.0)
        )
        prem = (lagged_close.where(valid_ratio) / lagged_nav.where(valid_ratio)) - 1.0
        prem = prem.where(prem.abs() <= max_abs_prem)
        # Fail-closed freshness guard: skip if lagged NAV is stale beyond max_nav_staleness sessions
        if not prem.tail(max_nav_staleness).notna().any():
            if prem.notna().any():
                stale_nav_skipped = True
            continue

        prem_tail = prem.dropna().tail(z_window)
        if len(prem_tail) < max(15, z_window // 2):
            continue
        latest_prem = float(prem_tail.iloc[-1])
        mean_prem = float(prem_tail.mean())
        std_prem = float(prem_tail.std(ddof=1))
        if not math.isfinite(std_prem) or std_prem <= 1e-6:
            continue
        z_score = (latest_prem - mean_prem) / std_prem

        closes = px_hfq["close"].astype(float).to_numpy()
        if (closes <= 0).any() or not np.isfinite(closes).all():
            continue
        latest_close = float(closes[-1])
        ma_trend = float(np.mean(closes[-trend_window:]))
        rets = np.diff(closes[-(vol_window + 1) :]) / closes[-(vol_window + 1) : -1]
        ann_vol = float(np.std(rets, ddof=1) * math.sqrt(243.0)) if len(rets) >= 2 else vol_floor
        if not math.isfinite(ann_vol) or ann_vol <= 1e-6:
            ann_vol = vol_floor

        trend_ok = latest_close > ma_trend
        cheap_ok = (z_score < z_entry) and (latest_prem < max_raw_prem)
        meta = meta_by_code[code]
        row = {
            "security_code": code,
            "sleeve": meta["sleeve"],
            "tracking_index_id": meta["tracking_index_id"],
            "clone_group_id": meta["clone_group_id"],
            "premium_lagged": latest_prem,
            "premium_zscore": float(z_score),
            "score_raw": float(-z_score),
            "trend_ok": bool(trend_ok),
            "ann_vol": ann_vol,
        }
        obs_rows.append(row)
        if trend_ok and cheap_ok:
            candidates.append(row)

    if not obs_rows and not stale_nav_skipped:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_QDII_HISTORY",),
        )

    candidates.sort(key=lambda r: (float(r["premium_zscore"]), str(r["security_code"])))
    selected = candidates[:top_n]
    max_sleeve = (
        float(request.runtime.max_sleeve_weight)
        if getattr(request.runtime, "max_sleeve_weight", None) is not None
        else 1.0
    )

    final_weights: dict[str, float] = {}
    if selected:
        raw = {
            str(r["security_code"]): min(
                vol_floor / max(float(r["ann_vol"]), vol_floor), max_single
            )
            for r in selected
        }
        tot = sum(raw.values())
        scale = min(1.0, max_risky_total / tot) if tot > max_risky_total else 1.0
        for code, val in raw.items():
            final_weights[code] = min(val * scale, max_single)
        _cap_sleeve_weights(final_weights, meta_by_code, max_sleeve)

    idle = max(0.0, 1.0 - sum(final_weights.values()))
    def_ladder = [c for c in defensive_codes if c in meta_by_code]
    for dcode in def_ladder:
        if idle <= 1e-12:
            break
        d_sleeve = str(meta_by_code[dcode]["sleeve"])
        sleeve_used = sum(
            w for c, w in final_weights.items() if str(meta_by_code[c]["sleeve"]) == d_sleeve
        )
        sleeve_room = max(0.0, max_sleeve - sleeve_used)
        room = min(max(0.0, max_single - final_weights.get(dcode, 0.0)), sleeve_room)
        def_w = min(idle, room)
        if def_w > 1e-12:
            final_weights[dcode] = final_weights.get(dcode, 0.0) + def_w
            idle -= def_w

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
                "premium_zscore": float(obs.get("premium_zscore", 0.0)),
                "target_weight": float(weight),
            }
        )

    invested = sum(float(r["target_weight"]) for r in target_rows)
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-9 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="qdii_premium_zscore_trend_guard",
        cash_target_weight=cash_target,
    )


def _cap_sleeve_weights(
    weights: dict[str, float],
    meta_by_code: dict[str, pd.Series],
    max_sleeve: float,
) -> None:
    """Proportionally trim any sleeve exceeding max_sleeve in place."""
    if max_sleeve >= 1.0 - 1e-12:
        return
    by_sleeve: dict[str, list[str]] = {}
    for code, w in weights.items():
        if w > 1e-12 and code in meta_by_code:
            by_sleeve.setdefault(str(meta_by_code[code]["sleeve"]), []).append(code)
    for sleeve_codes in by_sleeve.values():
        total = sum(weights[c] for c in sleeve_codes)
        if total > max_sleeve + 1e-12:
            factor = max_sleeve / total
            for c in sleeve_codes:
                weights[c] = weights[c] * factor
