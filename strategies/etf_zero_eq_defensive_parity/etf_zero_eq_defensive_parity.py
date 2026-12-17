"""Zero-Equity-Beta Bond-Duration + Gold + Commodity Trend Parity ETF Strategy."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Allocate by inverse volatility across non-equity defensive ETFs above MA(trend_window)."""
    signal = request.runtime.signal_config
    trend_window = max(10, int(signal.get("trend_window", 60)))
    vol_window = max(10, int(signal.get("vol_window", 60)))
    vol_floor = max(1e-4, float(signal.get("vol_floor", 0.03)))
    anchor_code = str(signal.get("anchor_security_code", "511010.SH")).strip()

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
    cfg_codes = signal.get("asset_codes")
    if cfg_codes:
        allowed = {str(c).strip() for c in cfg_codes}
        codes = sorted(c for c in meta_by_code if c in allowed)
    else:
        codes = sorted(
            c
            for c, row in meta_by_code.items()
            if str(row.get("sleeve", "")).strip() in {"defensive", "commodity", "bond"}
            or c == anchor_code
        )
    prices = request.data.history(codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    min_bars = max(trend_window, vol_window + 1)
    inv_vol: dict[str, float] = {}
    obs_rows: list[dict[str, object]] = []

    for code in codes:
        series = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
        )
        if len(series) < min_bars or (series <= 0).any():
            continue
        arr = series.to_numpy(dtype=float)
        ma_val = float(np.mean(arr[-trend_window:]))
        rets = np.diff(arr[-(vol_window + 1) :]) / arr[-(vol_window + 1) : -1]
        ann_vol = float(np.std(rets, ddof=1) * math.sqrt(243.0))
        if not (math.isfinite(ma_val) and math.isfinite(ann_vol) and ann_vol > 1e-6):
            continue
        above_ma = bool(arr[-1] > ma_val)
        active = (code == anchor_code) or above_ma
        if active:
            inv_vol[code] = 1.0 / max(ann_vol, vol_floor)
        obs_rows.append(
            {
                "security_code": code,
                "close": float(arr[-1]),
                "ma": ma_val,
                "ann_vol": ann_vol,
                "active": active,
                "score_raw": float(inv_vol.get(code, 0.0)),
            }
        )

    if not inv_vol:
        if anchor_code in meta_by_code:
            inv_vol[anchor_code] = 1.0
        else:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=pd.DataFrame(obs_rows),
                status="NO_REBALANCE",
                reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
            )

    tot_iv = sum(inv_vol.values())
    target_rows: list[dict[str, object]] = []
    for code, iv in sorted(inv_vol.items()):
        w = float(iv / tot_iv)
        if w <= 1e-12:
            continue
        meta = meta_by_code[code]
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(iv),
                "target_weight": w,
            }
        )

    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="zero_eq_defensive_parity_monthly",
    )
