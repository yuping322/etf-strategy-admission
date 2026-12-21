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


def _has_valid_price(prices: pd.DataFrame, code: str) -> bool:
    if prices.empty or "security_code" not in prices.columns or "close" not in prices.columns:
        return False
    sub = prices.loc[prices["security_code"].astype(str).eq(code), "close"]
    if sub.empty:
        return False
    vals = pd.to_numeric(sub, errors="coerce").to_numpy(dtype=float)
    return bool(np.any(np.isfinite(vals) & (vals > 0.0)))


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Allocate by inverse volatility across non-equity defensive ETFs above MA(trend_window)."""
    signal = request.runtime.signal_config
    trend_window = max(10, int(signal.get("trend_window", signal.get("trend_ma_window", 60))))
    vol_window = max(10, int(signal.get("vol_window", 60)))
    vol_floor = max(1e-4, float(signal.get("vol_floor", 0.03)))
    inv_vol_power = max(0.0, float(signal.get("inv_vol_power", 1.0)))

    anchor_code = str(signal.get("anchor_security_code", "511010.SH")).strip()
    bond_raw = signal.get("bond_codes")
    bond_codes = (
        {str(c).strip() for c in bond_raw}
        if isinstance(bond_raw, (list, tuple, set)) and bond_raw
        else {anchor_code}
    )
    long_bond_raw = signal.get("long_bond_codes")
    has_long_bond_guard = isinstance(long_bond_raw, (list, tuple, set)) and len(long_bond_raw) > 0
    long_bond_codes = {str(c).strip() for c in long_bond_raw} if has_long_bond_guard else set()
    long_bond_ma_window = max(10, int(signal.get("long_bond_ma_window", 120)))

    gate_anchor_by_trend = bool(signal.get("gate_anchor_by_trend", False))
    anchor_trend_window = max(10, int(signal.get("anchor_trend_window", trend_window)))
    cash_fallback_code = str(
        signal.get("cash_fallback_code", signal.get("mmf_code", "511880.SH"))
    ).strip()
    raw_max_single_cfg = signal.get("max_single_weight")
    runtime_cap = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else 1.0
    )
    max_single = (
        min(float(raw_max_single_cfg), runtime_cap)
        if raw_max_single_cfg is not None
        else runtime_cap
    )
    raw_stale = signal.get("max_stale_calendar_days")
    max_stale_days = int(raw_stale) if raw_stale is not None else None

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
    cfg_codes = signal.get("asset_codes") or signal.get("allowed_codes")
    if cfg_codes:
        allowed = {str(c).strip() for c in cfg_codes}
        codes = sorted(c for c in meta_by_code if c in allowed)
    else:
        codes = sorted(
            c
            for c, row in meta_by_code.items()
            if str(row.get("sleeve", "")).strip() in {"defensive", "commodity", "bond"}
            or c in bond_codes
        )
    if not codes:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("NO_ELIGIBLE_NON_EQUITY_UNIVERSE",),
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

    as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()
    min_bars = max(trend_window, vol_window + 1)
    inv_vol: dict[str, float] = {}
    obs_rows: list[dict[str, object]] = []
    anchor_below_ma = False
    long_bond_gated_out = False

    for code in codes:
        if code == cash_fallback_code and (
            (gate_anchor_by_trend and code != anchor_code) or has_long_bond_guard
        ):
            continue
        sub = (
            prices.loc[prices["security_code"].astype(str).eq(code), ["trade_date", "close"]]
            .dropna(subset=["trade_date", "close"])
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
        )
        if len(sub) < min_bars:
            continue
        if max_stale_days is not None:
            raw_latest = pd.Timestamp(sub["trade_date"].iloc[-1])
            if pd.isna(raw_latest):
                continue
            if raw_latest.tzinfo is not None:
                raw_latest = raw_latest.tz_convert("Asia/Shanghai").tz_localize(None)
            if int((as_of_ts - raw_latest.normalize()).days) > max_stale_days:
                continue

        arr = pd.to_numeric(sub["close"], errors="coerce").to_numpy(dtype=float)
        if not np.isfinite(arr).all() or (arr <= 0.0).any():
            continue

        is_bond = code in bond_codes
        is_long_bond = code in long_bond_codes
        if is_long_bond and len(arr) >= long_bond_ma_window:
            ma_val = float(np.mean(arr[-long_bond_ma_window:]))
            above_ma = bool(math.isfinite(ma_val) and ma_val > 0.0 and arr[-1] > ma_val)
            active = above_ma
            if not active:
                long_bond_gated_out = True
        elif code == anchor_code and gate_anchor_by_trend:
            if len(arr) < anchor_trend_window:
                continue
            ma_val = float(np.mean(arr[-anchor_trend_window:]))
            above_ma = bool(math.isfinite(ma_val) and ma_val > 0.0 and arr[-1] > ma_val)
            active = above_ma
            if not above_ma:
                anchor_below_ma = True
        else:
            ma_val = float(np.mean(arr[-trend_window:]))
            above_ma = bool(math.isfinite(ma_val) and ma_val > 0.0 and arr[-1] > ma_val)
            active = is_bond or above_ma

        rets = np.diff(arr[-(vol_window + 1) :]) / arr[-(vol_window + 1) : -1]
        if not np.isfinite(rets).all():
            continue
        ann_vol = float(np.std(rets, ddof=1) * math.sqrt(243.0))
        if not (math.isfinite(ma_val) and math.isfinite(ann_vol) and ann_vol > 1e-6):
            continue
        if active:
            inv_vol[code] = (1.0 / max(ann_vol, vol_floor)) ** inv_vol_power
        obs_rows.append(
            {
                "security_code": code,
                "close": float(arr[-1]),
                "ma": ma_val,
                "ann_vol": ann_vol,
                "active": active,
                "is_bond": is_bond,
                "above_ma": above_ma,
                "score_raw": float(inv_vol.get(code, 0.0)),
            }
        )

    # Bond-duration protection: route defensive slot to MMF when anchor/long bond breaks MA.
    if (
        ((gate_anchor_by_trend and anchor_below_ma) or long_bond_gated_out)
        and cash_fallback_code in meta_by_code
        and _has_valid_price(prices, cash_fallback_code)
    ):
        inv_vol[cash_fallback_code] = max(
            inv_vol.get(cash_fallback_code, 0.0),
            (1.0 / vol_floor) ** inv_vol_power,
        )

    if not inv_vol:
        for cand in (
            (cash_fallback_code if (gate_anchor_by_trend or has_long_bond_guard) else anchor_code),
            anchor_code,
            cash_fallback_code,
        ):
            if cand and cand in meta_by_code and _has_valid_price(prices, cand):
                inv_vol[cand] = 1.0
                break
        if not inv_vol:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=pd.DataFrame(obs_rows),
                status="NO_REBALANCE",
                reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
            )

    s = pd.Series(inv_vol, dtype=float)
    s = s / float(s.sum())
    if max_single < 1.0 - 1e-9:
        for _ in range(8):
            excess = float((s - max_single).clip(lower=0.0).sum())
            if excess <= 1e-10:
                break
            s = s.clip(upper=max_single)
            uncapped = s[s < max_single - 1e-10].index
            if len(uncapped) == 0:
                break
            uncapped_sum = float(s.loc[uncapped].sum())
            if uncapped_sum <= 1e-12:
                break
            s.loc[uncapped] = s.loc[uncapped] + excess * (s.loc[uncapped] / uncapped_sum)

    total_w = float(s.sum())
    if (
        total_w < 1.0 - 1e-6
        and cash_fallback_code in meta_by_code
        and _has_valid_price(prices, cash_fallback_code)
    ):
        rem = 1.0 - total_w
        cur_mmf = float(s.get(cash_fallback_code, 0.0))
        add_mmf = min(rem, max(0.0, max_single - cur_mmf))
        if add_mmf > 1e-12:
            s[cash_fallback_code] = cur_mmf + add_mmf
            total_w = float(s.sum())

    if total_w > 1.0 + 1e-9:
        s = s / total_w
        total_w = 1.0
    cash_weight = max(0.0, 1.0 - total_w)

    target_rows: list[dict[str, object]] = []
    for code, w_raw in sorted(s.items()):
        w = float(w_raw)
        if w <= 1e-12:
            continue
        meta = meta_by_code[str(code)]
        target_rows.append(
            {
                "security_code": str(code),
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(inv_vol.get(str(code), 0.0)),
                "target_weight": w,
            }
        )

    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="zero_eq_defensive_parity_monthly",
        cash_target_weight=cash_weight if cash_weight > 1e-12 else None,
    )
