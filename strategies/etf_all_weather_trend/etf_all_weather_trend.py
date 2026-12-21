"""6-Asset All-Weather Trend-Risk Parity ETF strategy (v4.1) for etf-strategy-admission."""

from __future__ import annotations

import math
from collections.abc import Mapping

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)

DEFAULT_ASSET_RULES: dict[str, str] = {
    "159915.SZ": "ma_channel",
    "510880.SH": "core_hold",
    "513100.SH": "llt_multi",
    "513180.SH": "alligator",
    "518880.SH": "llt_multi",
    "511260.SH": "core_hold",
}


def _llt_series(close: pd.Series, d: int) -> pd.Series:
    """Compute causal Low-Lag Trendline (LLT) filter over a positive close series."""
    vals = close.to_numpy(dtype=float)
    alpha = 2.0 / (float(d) + 1.0)
    n = len(vals)
    llt = np.zeros(n, dtype=float)
    if n == 0:
        return pd.Series(dtype=float, index=close.index)
    llt[0] = vals[0]
    if n > 1:
        llt[1] = vals[1]
    a2 = alpha * alpha
    c0 = alpha - a2 / 4.0
    c1 = a2 / 2.0
    c2 = alpha - 3.0 * a2 / 4.0
    k1 = 2.0 * (1.0 - alpha)
    k2 = (1.0 - alpha) ** 2
    for i in range(2, n):
        llt[i] = (
            c0 * vals[i] + c1 * vals[i - 1] - c2 * vals[i - 2] + k1 * llt[i - 1] - k2 * llt[i - 2]
        )
    return pd.Series(llt, index=close.index)


def sig_ma_channel(
    df: pd.DataFrame,
    short_w: int = 20,
    long_w: int = 60,
) -> pd.Series:
    """Dual moving-average + Donchian channel breakout signal (0.0 or 1.0)."""
    close = df["close"]
    high = df["high"] if "high" in df.columns else close
    low = df["low"] if "low" in df.columns else close
    ma_s = close.rolling(short_w).mean()
    ma_l = close.rolling(long_w).mean()
    up_ch = high.rolling(short_w).max().shift(1)
    dn_ch = low.rolling(short_w).min().shift(1)
    sig = pd.Series(np.nan, index=df.index, dtype=float)
    sig[(ma_s > ma_l) | (close > up_ch)] = 1.0
    sig[(ma_s < ma_l) & (close < dn_ch)] = 0.0
    return sig.ffill().fillna(0.0)


def sig_alligator(df: pd.DataFrame) -> pd.Series:
    """Bill Williams Alligator trend signal on median price (0.0 or 1.0)."""
    close = df["close"]
    high = df["high"] if "high" in df.columns else close
    low = df["low"] if "low" in df.columns else close
    mp = (high + low) / 2.0
    jaw = mp.ewm(alpha=1.0 / 13.0, adjust=False).mean().shift(8)
    teeth = mp.ewm(alpha=1.0 / 8.0, adjust=False).mean().shift(5)
    lips = mp.ewm(alpha=1.0 / 5.0, adjust=False).mean().shift(3)
    sig = pd.Series(np.nan, index=df.index, dtype=float)
    sig[(close > lips) & (lips > teeth) & (teeth > jaw)] = 1.0
    sig[(close < jaw) | ((lips < teeth) & (teeth < jaw))] = 0.0
    return sig.ffill().fillna(0.0)


def sig_llt_multi_confirm(
    df: pd.DataFrame,
    periods: tuple[int, ...] = (25, 35, 50),
) -> pd.Series:
    """Multi-period LLT 2-day slope confirmation ladder in [0.0, 1.0]."""
    close = df["close"]
    votes: list[pd.Series] = []
    for d in periods:
        llt = _llt_series(close, int(d))
        up = llt > llt.shift(1)
        dn = llt < llt.shift(1)
        s = pd.Series(np.nan, index=df.index, dtype=float)
        s[up & up.shift(1)] = 1.0
        s[dn & dn.shift(1)] = 0.0
        votes.append(s.ffill().fillna(0.0))
    if not votes:
        return pd.Series(0.0, index=df.index, dtype=float)
    return sum(votes) / float(len(votes))  # type: ignore[return-value]


def get_monthly_conservative_vol(
    ret: pd.Series,
    short_w: int = 20,
    long_w: int = 60,
) -> tuple[float, bool]:
    """Lock max(short_vol, long_vol) at the start of each calendar month."""
    v_s = ret.rolling(short_w).std() * math.sqrt(242.0)
    v_l = ret.rolling(long_w).std() * math.sqrt(242.0)
    v_cons = np.maximum(v_s, v_l)

    cur_dt = pd.Timestamp(ret.index[-1])
    idx = pd.DatetimeIndex(ret.index)
    same_month = (idx.year == cur_dt.year) & (idx.month == cur_dt.month)
    month_dates = idx[same_month]
    first_day = month_dates[0]
    is_first_day = bool(cur_dt == first_day)

    prev_dates = idx[idx < first_day]
    if len(prev_dates) > 0 and pd.notna(v_cons.loc[prev_dates[-1]]):
        locked = float(v_cons.loc[prev_dates[-1]])
    elif pd.notna(v_cons.iloc[-1]):
        locked = float(v_cons.iloc[-1])
    else:
        locked = 0.15
    if not math.isfinite(locked) or locked <= 0.0:
        locked = 0.15
    return locked, is_first_day


def _extract_asset_frame(prices: pd.DataFrame, code: str) -> pd.DataFrame:
    sub = prices.loc[prices["security_code"].astype(str).eq(code)].copy()
    if sub.empty:
        return pd.DataFrame()
    sub["trade_date"] = pd.to_datetime(sub["trade_date"])
    sub = sub.sort_values("trade_date", kind="mergesort").drop_duplicates(
        subset=["trade_date"], keep="last"
    )
    sub = sub.set_index("trade_date")
    for col in ("open", "high", "low", "close"):
        if col in sub.columns:
            sub[col] = pd.to_numeric(sub[col], errors="coerce").astype(float)
    if "close" not in sub.columns:
        return pd.DataFrame()
    sub = sub.dropna(subset=["close"])
    sub = sub[np.isfinite(sub["close"]) & (sub["close"] > 0.0)]
    if "high" in sub.columns:
        sub["high"] = sub["high"].where(
            np.isfinite(sub["high"]) & (sub["high"] > 0.0), sub["close"]
        )
    if "low" in sub.columns:
        sub["low"] = sub["low"].where(np.isfinite(sub["low"]) & (sub["low"] > 0.0), sub["close"])
    return sub


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Compute v4.1 6-asset all-weather trend-risk weights with monthly vol lock and 3% buffer."""
    signal = request.runtime.signal_config
    target_vol = float(signal.get("target_vol", 0.025))
    vol_floor = max(1e-4, float(signal.get("vol_floor", 0.03)))
    cap_per_asset = float(signal.get("cap_per_asset", 0.25))
    vol_short_w = max(5, int(signal.get("vol_short_window", 20)))
    vol_long_w = max(vol_short_w, int(signal.get("vol_long_window", 60)))
    rebal_buffer = max(0.0, float(signal.get("rebal_buffer", 0.03)))
    sig_change_thr = max(0.0, float(signal.get("signal_change_threshold", 0.25)))
    ma_short_w = max(2, int(signal.get("ma_short_window", 20)))
    ma_long_w = max(ma_short_w + 1, int(signal.get("ma_long_window", 60)))
    raw_llt = signal.get("llt_periods", [25, 35, 50])
    llt_periods = (
        tuple(max(3, int(p)) for p in raw_llt)
        if isinstance(raw_llt, (list, tuple))
        else (25, 35, 50)
    )
    min_bars = max(vol_long_w + 1, ma_long_w + 1, int(signal.get("min_history_bars", 65)))
    cash_code = str(signal.get("cash_security_code", "")).strip()

    raw_rules = signal.get("asset_rules")
    if isinstance(raw_rules, Mapping) and raw_rules:
        asset_rules = {str(k).strip(): str(v).strip() for k, v in raw_rules.items()}
    else:
        asset_rules = dict(DEFAULT_ASSET_RULES)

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
    active_codes = [c for c in sorted(asset_rules) if c in meta_by_code]
    if not active_codes:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("NO_CONFIGURED_ASSETS_IN_UNIVERSE",),
        )

    fetch_codes = list(active_codes)
    if cash_code and cash_code in meta_by_code and cash_code not in fetch_codes:
        fetch_codes.append(cash_code)

    try:
        prices = request.data.history(
            fetch_codes, fields=["open", "high", "low", "close", "amount"]
        )
    except KeyError:
        prices = request.data.history(fetch_codes, fields=["close"])

    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    budgets: dict[str, float] = {}
    cur_sigs: dict[str, float] = {}
    prev_sigs: dict[str, float] = {}
    obs_rows: list[dict[str, object]] = []
    is_month_start_any = False

    for code in active_codes:
        df = _extract_asset_frame(prices, code)
        if len(df) < min_bars:
            continue
        rule = asset_rules[code]
        if rule == "core_hold":
            sig_s = pd.Series(1.0, index=df.index, dtype=float)
        elif rule == "ma_channel":
            sig_s = sig_ma_channel(df, short_w=ma_short_w, long_w=ma_long_w)
        elif rule == "alligator":
            sig_s = sig_alligator(df)
        elif rule == "llt_multi":
            sig_s = sig_llt_multi_confirm(df, periods=llt_periods)
        else:
            raise ValueError(f"Unsupported asset signal rule '{rule}' for {code}")

        ret = df["close"].pct_change()
        locked_vol, is_first_day = get_monthly_conservative_vol(
            ret, short_w=vol_short_w, long_w=vol_long_w
        )
        is_month_start_any = is_month_start_any or is_first_day

        cur_sig = round(float(sig_s.iloc[-1]), 4)
        prev_sig = round(float(sig_s.iloc[-2]), 4) if len(sig_s) >= 2 else cur_sig
        w_raw = min(cap_per_asset, target_vol / max(locked_vol, vol_floor))

        budgets[code] = w_raw
        cur_sigs[code] = cur_sig
        prev_sigs[code] = prev_sig
        obs_rows.append(
            {
                "security_code": code,
                "rule": rule,
                "close": float(df["close"].iloc[-1]),
                "locked_vol": locked_vol,
                "raw_budget": w_raw,
                "prev_signal": prev_sig,
                "signal": cur_sig,
                "score_raw": float(w_raw * cur_sig),
            }
        )

    if not budgets:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(obs_rows),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_ASSET_HISTORY",),
        )

    max_total = (
        float(request.runtime.risk_budget.get("max_total_exposure", 1.0))
        if hasattr(request.runtime, "risk_budget")
        and isinstance(request.runtime.risk_budget, Mapping)
        else 1.0
    )
    tot_budget = sum(budgets.values())
    scale = (max_total / tot_budget) if tot_budget > max_total and tot_budget > 0.0 else 1.0

    target_weights: dict[str, float] = {}
    for code, b in budgets.items():
        w = float(b * scale * cur_sigs[code])
        if w > 1e-12:
            target_weights[code] = w

    # Park idle risk budget in cash ETF if configured and present in universe
    risk_sum = sum(target_weights.values())
    if cash_code and cash_code in meta_by_code:
        cash_w = max(0.0, max_total - risk_sum)
        if cash_w > 1e-12:
            target_weights[cash_code] = cash_w

    # 3% drift buffer when portfolio state is available and no signal flipped
    p_state = getattr(request, "portfolio_state", None)
    if p_state is not None and getattr(p_state, "positions", None):
        sig_flipped = any(abs(cur_sigs[c] - prev_sigs[c]) >= sig_change_thr for c in budgets)
        if not sig_flipped and not is_month_start_any and rebal_buffer > 0.0:
            nav = float(getattr(p_state, "nav", 0.0) or 0.0)
            if nav > 0.0:
                max_drift = 0.0
                all_check_codes = set(target_weights) | set(p_state.positions)
                for c in all_check_codes:
                    pos = p_state.positions.get(c)
                    cur_w = (
                        float(getattr(pos, "market_value", 0.0) / nav) if pos is not None else 0.0
                    )
                    tgt_w = float(target_weights.get(c, 0.0))
                    max_drift = max(max_drift, abs(tgt_w - cur_w))
                if max_drift < rebal_buffer:
                    return make_target_portfolio(
                        request,
                        pd.DataFrame(),
                        observations=pd.DataFrame(obs_rows),
                        status="NO_REBALANCE",
                        reason_codes=("WITHIN_REBALANCE_BUFFER",),
                    )

    target_rows: list[dict[str, object]] = []
    for code, w in sorted(target_weights.items()):
        meta = meta_by_code[code]
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(w),
                "target_weight": float(w),
            }
        )

    reason = (
        "all_weather_trend_v41_monthly_rebalance"
        if is_month_start_any
        else "all_weather_trend_v41_signal_update"
    )
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason=reason,
    )
