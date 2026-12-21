"""Global Offensive 4-Leader Slow-Trend (MA200) ETF Strategy."""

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


def _coerce_bool(value: object) -> bool:
    """Safely coerce metadata flags without treating NaN or 'false' as True."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return (not math.isnan(value)) and value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y"}
    return False


def _to_naive_timestamp(val: object) -> pd.Timestamp | None:
    """Normalize any timestamp-like value to tz-naive Timestamp for safe day diffs."""
    ts = pd.to_datetime(val, errors="coerce")
    if pd.isna(ts):
        return None
    ts_obj = pd.Timestamp(ts)
    return ts_obj.tz_localize(None) if ts_obj.tzinfo is not None else ts_obj


def _latest_qdii_premium(
    nav_df: pd.DataFrame | None,
    code: str,
    close_val: float,
    as_of: pd.Timestamp,
    max_stale_days: int = 10,
) -> float | None:
    """Return latest PIT (close / ref_nav - 1.0) for ``code`` if fresh and valid."""
    if nav_df is None or nav_df.empty or close_val <= 0 or not math.isfinite(close_val):
        return None
    sub = nav_df.loc[nav_df["security_code"].astype(str).eq(code)]
    if sub.empty:
        return None
    sub = sub.sort_values("trade_date")
    last = sub.iloc[-1]
    last_dt = _to_naive_timestamp(last["trade_date"])
    as_of_naive = _to_naive_timestamp(as_of)
    if last_dt is None or as_of_naive is None:
        return None
    delta_days = (as_of_naive - last_dt).days
    if delta_days < 0 or delta_days > max_stale_days:
        return None
    iopv = float(last["iopv"]) if "iopv" in sub.columns and pd.notna(last["iopv"]) else float("nan")
    nav = float(last["nav"]) if "nav" in sub.columns and pd.notna(last["nav"]) else float("nan")
    ref = iopv if (math.isfinite(iopv) and iopv > 0) else nav
    if not math.isfinite(ref) or ref <= 0:
        return None
    return float(close_val / ref - 1.0)


def _has_valid_price(prices: pd.DataFrame, code: str) -> bool:
    if prices.empty or "security_code" not in prices.columns or "close" not in prices.columns:
        return False
    sub = prices.loc[prices["security_code"].astype(str).eq(code), "close"]
    if sub.empty:
        return False
    vals = pd.to_numeric(sub, errors="coerce").to_numpy(dtype=float)
    return bool(np.any(np.isfinite(vals) & (vals > 0.0)))


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Hold global leaders above MA(trend_window) with QDII premium & bond-duration gates."""
    signal = request.runtime.signal_config
    trend_window = max(20, int(signal.get("trend_window", 200)))
    max_single_cfg = min(1.0, max(0.1, float(signal.get("max_single_weight", 0.45))))
    runtime_cap = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else 1.0
    )
    max_single = min(max_single_cfg, runtime_cap)
    anchor_code = str(signal.get("anchor_security_code", "511010.SH")).strip()
    gate_anchor_by_trend = bool(signal.get("gate_anchor_by_trend", False))
    bond_trend_window = max(10, int(signal.get("bond_trend_window", 60)))
    cash_fallback_code = str(signal.get("cash_fallback_code", "511880.SH")).strip()
    raw_max_prem = signal.get("max_premium_rate")
    max_premium_rate = float(raw_max_prem) if raw_max_prem is not None else None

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
        codes = sorted(meta_by_code)

    if not codes:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("EMPTY_UNIVERSE",),
        )

    fetch_codes = sorted(
        set(codes)
        | ({anchor_code} if anchor_code in meta_by_code else set())
        | (
            {cash_fallback_code}
            if (gate_anchor_by_trend and cash_fallback_code in meta_by_code)
            else set()
        )
    )
    prices = request.data.history(fetch_codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    nav_df: pd.DataFrame | None = None
    raw_close_map: dict[str, float] = {}
    if max_premium_rate is not None:
        try:
            nav_df = request.data.dataset("etf_nav_iopv")
        except Exception:
            nav_df = None
        if nav_df is not None and not nav_df.empty:
            raw_px = request.data.history(fetch_codes, fields=["close"], price_mode="raw")
            if not raw_px.empty:
                for c_key, grp in raw_px.groupby("security_code"):
                    s_raw = grp.sort_values("trade_date")["close"].dropna().astype(float)
                    if not s_raw.empty:
                        raw_close_map[str(c_key)] = float(s_raw.iloc[-1])
    as_of_ts = pd.Timestamp(request.context.as_of_date)

    active_codes: list[str] = []
    obs_rows: list[dict[str, Any]] = []
    for code in codes:
        if code in {anchor_code, cash_fallback_code}:
            continue
        series = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
        )
        if len(series) < trend_window or (series <= 0).any():
            continue
        arr = series.to_numpy(dtype=float)
        ma_val = float(np.mean(arr[-trend_window:]))
        if not math.isfinite(ma_val) or ma_val <= 0:
            continue
        above = bool(arr[-1] > ma_val)

        prem_val: float | None = None
        prem_blocked = False
        is_cross_border = _coerce_bool(meta_by_code[code].get("cross_border", False))
        if max_premium_rate is not None and is_cross_border and code in raw_close_map:
            prem_val = _latest_qdii_premium(nav_df, code, raw_close_map[code], as_of_ts)
            if prem_val is not None and prem_val > max_premium_rate:
                prem_blocked = True

        if above and not prem_blocked:
            active_codes.append(code)
        obs_rows.append(
            {
                "security_code": code,
                "close": float(arr[-1]),
                "ma": ma_val,
                "active": bool(above and not prem_blocked),
                "qdii_premium": prem_val,
                "premium_blocked": prem_blocked,
                "score_raw": float(arr[-1] / ma_val - 1.0),
            }
        )

    # Determine defensive park instrument (with optional bond-duration protection)
    park_code = anchor_code
    if gate_anchor_by_trend and anchor_code in meta_by_code and cash_fallback_code in meta_by_code:
        a_series = (
            prices.loc[prices["security_code"].astype(str).eq(anchor_code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")["close"]
            .dropna()
            .astype(float)
        )
        if len(a_series) >= bond_trend_window and not (a_series <= 0).any():
            a_arr = a_series.to_numpy(dtype=float)
            a_ma = float(np.mean(a_arr[-bond_trend_window:]))
            if math.isfinite(a_ma) and a_arr[-1] < a_ma:
                park_code = cash_fallback_code

    def _pick_priced_park() -> str | None:
        for cand in (park_code, anchor_code, cash_fallback_code):
            if cand and cand in meta_by_code and _has_valid_price(prices, cand):
                return cand
        return None

    chosen_park = _pick_priced_park()
    weights: dict[str, float] = {}
    if active_codes:
        per = min(max_single, 1.0 / len(active_codes))
        for code in active_codes:
            weights[code] = per
        residual = max(0.0, 1.0 - per * len(active_codes))
        if residual > 1e-12:
            if chosen_park is not None:
                weights[chosen_park] = min(runtime_cap, residual)
            else:
                w_sum = sum(weights.values())
                if w_sum > 0:
                    weights = {c: min(max_single, v / w_sum) for c, v in weights.items()}
    else:
        if chosen_park is not None:
            weights[chosen_park] = min(runtime_cap, 1.0)
        else:
            return make_target_portfolio(
                request,
                pd.DataFrame(),
                observations=pd.DataFrame(obs_rows),
                status="READY",
                cash_target_weight=1.0,
                rebalance_reason="global_offensive_trend_all_risk_off",
            )

    score_map = {str(r["security_code"]): float(r["score_raw"]) for r in obs_rows}
    target_rows: list[dict[str, Any]] = []
    for code, w in sorted(weights.items()):
        if w <= 1e-12:
            continue
        meta = meta_by_code[code]
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(score_map.get(code, 0.0)),
                "target_weight": float(w),
            }
        )

    invested = sum(float(r["target_weight"]) for r in target_rows)
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="global_offensive_slow_trend_monthly",
        cash_target_weight=cash_target,
    )
