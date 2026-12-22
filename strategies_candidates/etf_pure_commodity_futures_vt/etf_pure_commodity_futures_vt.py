"""#29 Pure 3-Commodity Futures ETF Trend + 8% VolTarget (with optional #39a USD guard)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Trade pure domestic commodity futures ETFs (159980/159981/159985) via MA trend + 8% VT."""
    signal = request.runtime.signal_config
    comm_codes = tuple(
        str(c).strip()
        for c in signal.get("commodity_codes", ["159980.SZ", "159981.SZ", "159985.SZ"])
    )
    ma_windows = tuple(int(w) for w in signal.get("ma_windows", [20, 60, 120]))
    vol_window = max(15, int(signal.get("vol_window", 60)))
    target_vol = max(0.02, float(signal.get("target_vol", 0.08)))
    vol_floor = max(0.02, float(signal.get("vol_floor", 0.06)))
    cash_code = str(signal.get("cash_code", "511880.SH")).strip()
    use_usd_guard = bool(signal.get("use_usd_guard", False))
    usd_guard_scale = float(np.clip(float(signal.get("usd_guard_scale", 0.60)), 0.10, 1.0))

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
    candidate_codes = [c for c in dict.fromkeys([*comm_codes, cash_code]) if c in meta_by_code]
    prices = (
        request.data.history(candidate_codes, fields=["close"])
        if candidate_codes
        else pd.DataFrame()
    )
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
    min_w = min(ma_windows)
    if len(close_wide) < max(min_w, vol_window) + 2:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    rets = close_wide.pct_change(fill_method=None)

    # Optional #39a macro strong-USD / US-CN yield-spread widening guard (strictly lagged)
    macro_mult = 1.0
    if use_usd_guard:
        try:
            macro_df = request.data.dataset("macro_bond_yield")
        except KeyError:
            macro_df = pd.DataFrame()
        if not macro_df.empty and {"trade_date", "usd_cnh"}.issubset(macro_df.columns):
            as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()
            mdf = macro_df.copy()
            mdf["trade_date"] = pd.to_datetime(mdf["trade_date"])
            mdf = mdf.loc[mdf["trade_date"].dt.normalize() < as_of_ts].sort_values("trade_date")
            for col in ("usd_cnh", "us_10y", "cn_10y"):
                if col in mdf.columns:
                    mdf[col] = pd.to_numeric(mdf[col], errors="coerce").ffill()
            if len(mdf) >= 61 and mdf["usd_cnh"].notna().sum() >= 61:
                fx = mdf["usd_cnh"].dropna()
                fx_now = float(fx.iloc[-1])
                fx_ma60 = float(fx.tail(60).mean())
                fx_chg60 = fx_now / float(fx.iloc[-61]) - 1.0
                spread_widening = False
                if {"us_10y", "cn_10y"}.issubset(mdf.columns):
                    sp = (mdf["us_10y"] - mdf["cn_10y"]).dropna()
                    if len(sp) >= 61:
                        spread_widening = (float(sp.iloc[-1]) - float(sp.iloc[-61])) > 0.25
                if (fx_now > fx_ma60 and fx_chg60 > 0.005) or (
                    fx_now > fx_ma60 and spread_widening
                ):
                    macro_mult = usd_guard_scale

    raw_weights: dict[str, float] = {}
    scores: dict[str, float] = {}
    for code in comm_codes:
        if code not in meta_by_code or code not in close_wide.columns:
            continue
        s_px = close_wide[code].dropna()
        s_ret = rets[code].dropna().tail(vol_window)
        if len(s_px) < min_w + 1 or len(s_ret) < 15:
            continue
        votes = [
            1.0 if float(s_px.iloc[-1]) > float(s_px.tail(w).mean()) else 0.0
            for w in ma_windows
            if len(s_px) >= w
        ]
        if not votes:
            continue
        trend_score = float(np.mean(votes))
        scores[code] = trend_score
        if trend_score > 0.0:
            ann_vol = max(float(s_ret.std(ddof=1) * np.sqrt(243.0)), vol_floor)
            raw_weights[code] = trend_score / ann_vol

    final_weights: dict[str, float] = {}
    if raw_weights:
        w_sum = sum(raw_weights.values())
        norm_w = {c: v / w_sum for c, v in raw_weights.items()}
        sel_cols = list(norm_w.keys())
        w_vec = np.array([norm_w[c] for c in sel_cols], dtype=float)
        port_ret = rets[sel_cols].dropna().tail(vol_window)
        if len(port_ret) >= 15:
            realized_vol = float(
                np.std(port_ret.to_numpy(dtype=float) @ w_vec, ddof=1) * np.sqrt(243.0)
            )
        else:
            realized_vol = target_vol
        avg_vote = float(np.mean([scores[c] for c in sel_cols]))
        scale = min(1.0, (target_vol / max(realized_vol, vol_floor)) * avg_vote * macro_mult)
        for c, w in norm_w.items():
            final_weights[c] = w * scale

    idle = max(0.0, 1.0 - sum(final_weights.values()))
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
        rebalance_reason="pure_commodity_futures_vt",
        cash_target_weight=cash_target,
    )
