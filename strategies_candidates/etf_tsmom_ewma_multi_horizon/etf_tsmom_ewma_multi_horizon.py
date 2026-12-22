"""#27 Continuous Multi-Horizon (20/60/120/252d) TSMOM x EWMA Risk Parity."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    cap_weights_with_cash,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Allocate long-only continuous multi-horizon TSMOM scaled by EWMA volatility."""
    signal = request.runtime.signal_config
    horizons = tuple(int(h) for h in signal.get("tsmom_horizons", [20, 60, 120, 252]))
    ewma_span = max(10, int(signal.get("ewma_span", 60)))
    target_vol = max(0.02, float(signal.get("target_vol", 0.08)))
    vol_floor = max(0.02, float(signal.get("vol_floor", 0.04)))
    cash_code = str(signal.get("cash_code", "511880.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.20))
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
    all_codes = list(meta_by_code.keys())
    prices = request.data.history(all_codes, fields=["close"])
    if prices.empty or not {"trade_date", "security_code", "close"}.issubset(prices.columns):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    px = prices.copy()
    px["trade_date"] = pd.to_datetime(px["trade_date"])
    px["close"] = pd.to_numeric(px["close"], errors="coerce")
    close_wide = (
        px.pivot_table(index="trade_date", columns="security_code", values="close", aggfunc="last")
        .sort_index()
        .replace([np.inf, -np.inf], np.nan)
    )
    min_h = min(horizons)
    if len(close_wide) < max(min_h, ewma_span) + 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    rets = close_wide.pct_change(fill_method=None)
    risky_codes = [c for c in meta_by_code if c != cash_code and c in close_wide.columns]

    raw_weights: dict[str, float] = {}
    scores: dict[str, float] = {}
    for code in risky_codes:
        s_px = close_wide[code].dropna()
        s_ret = rets[code].dropna()
        if len(s_px) < min_h + 1 or len(s_ret) < ewma_span:
            continue
        ewma_daily_vol = float(
            s_ret.ewm(span=ewma_span, min_periods=min(20, ewma_span)).std().iloc[-1]
        )
        if not np.isfinite(ewma_daily_vol) or ewma_daily_vol <= 1e-6:
            continue
        ann_vol = max(ewma_daily_vol * np.sqrt(243.0), vol_floor)

        sigs: list[float] = []
        for h in horizons:
            if len(s_px) > h:
                ret_h = float(s_px.iloc[-1] / s_px.iloc[-1 - h] - 1.0)
                if np.isfinite(ret_h):
                    z_h = ret_h / (ewma_daily_vol * np.sqrt(float(h)))
                    sigs.append(float(np.tanh(z_h)))
        if not sigs:
            continue
        sig_avg = float(np.mean(sigs))
        long_sig = max(0.0, sig_avg)
        scores[code] = sig_avg
        if long_sig > 1e-6:
            raw_weights[code] = long_sig / ann_vol

    final_weights: dict[str, float] = {}
    if raw_weights:
        w_sum = sum(raw_weights.values())
        norm_w = {c: v / w_sum for c, v in raw_weights.items()}
        # Apply target volatility scaling across active portfolio
        sel_cols = list(norm_w.keys())
        w_vec = np.array([norm_w[c] for c in sel_cols], dtype=float)
        port_ret = rets[sel_cols].dropna().tail(ewma_span)
        if len(port_ret) >= 15:
            realized_vol = float(
                np.std(port_ret.to_numpy(dtype=float) @ w_vec, ddof=1) * np.sqrt(243.0)
            )
        else:
            realized_vol = target_vol
        # Also scale by average positive signal strength so weak trends hold more cash
        avg_strength = float(np.mean([max(0.0, scores[c]) for c in sel_cols]))
        scale = min(1.0, (target_vol / max(realized_vol, vol_floor)) * max(0.25, avg_strength))
        scaled = {c: w * scale for c, w in norm_w.items()}
        capped, _ = cap_weights_with_cash(scaled, cap=max_single)
        risky_total = min(1.0, sum(scaled.values()))
        # Respect cap strictly without levering up
        final_weights = {c: min(max_single, w * risky_total) for c, w in capped.items()}

    total_risky = sum(final_weights.values())
    idle = max(0.0, 1.0 - total_risky)
    cash_target = 0.0
    if cash_code in meta_by_code and idle > 1e-12:
        final_weights[cash_code] = idle
    else:
        cash_target = idle

    rows = []
    for code, w in final_weights.items():
        if w <= 1e-12:
            continue
        meta = meta_by_code[code]
        rows.append(
            {
                "security_code": code,
                "sleeve": str(meta["sleeve"]),
                "tracking_index_id": str(meta["tracking_index_id"]),
                "clone_group_id": str(meta["clone_group_id"]),
                "score_raw": float(scores.get(code, 0.0)),
                "target_weight": float(w),
            }
        )
    ranked = pd.DataFrame(rows)
    return make_target_portfolio(
        request,
        ranked,
        observations=ranked,
        rebalance_reason="tsmom_ewma_multi_horizon",
        cash_target_weight=cash_target,
    )
