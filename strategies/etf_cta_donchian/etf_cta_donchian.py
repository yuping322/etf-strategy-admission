"""Cross-asset dual-speed Donchian CTA breakout with ATR inverse-volatility sizing."""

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
    """Compute stateless PIT Donchian breakout + ATR inverse-volatility target weights."""
    signal = request.runtime.signal_config
    slow_entry = max(5, int(signal.get("slow_entry_window", 55)))
    slow_exit = max(2, int(signal.get("slow_exit_window", 20)))
    fast_entry = max(3, int(signal.get("fast_entry_window", 25)))
    fast_exit = max(2, int(signal.get("fast_exit_window", 10)))
    slow_weight = float(signal.get("slow_weight", 0.5))
    fast_weight = float(signal.get("fast_weight", 0.5))
    atr_window = max(5, int(signal.get("atr_window", 20)))
    risk_unit = float(signal.get("daily_risk_unit", 0.0025))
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

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    codes = sorted(meta_by_code)
    prices = request.data.history(codes, fields=["high", "low", "close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_CTA_HISTORY",),
        )

    min_bars = max(slow_entry, fast_entry, atr_window) + 2
    raw_weights: dict[str, float] = {}
    obs_rows: list[dict[str, Any]] = []
    valid_assets = 0

    for code in codes:
        if code in defensive_set:
            continue
        sub = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .dropna(subset=["high", "low", "close"])
        )
        if len(sub) < min_bars:
            continue
        high = sub["high"].astype(float).to_numpy()
        low = sub["low"].astype(float).to_numpy()
        close = sub["close"].astype(float).to_numpy()
        if (close <= 0).any() or not (
            np.isfinite(high).all() and np.isfinite(low).all() and np.isfinite(close).all()
        ):
            continue

        valid_assets += 1
        sig_slow = (
            _replay_donchian_state(high, low, close, slow_entry, slow_exit)
            if slow_weight > 0
            else 0.0
        )
        sig_fast = (
            _replay_donchian_state(high, low, close, fast_entry, fast_exit)
            if fast_weight > 0
            else 0.0
        )
        composite_sig = slow_weight * sig_slow + fast_weight * sig_fast

        prev_close = np.roll(close, 1)
        prev_close[0] = close[0]
        tr = np.maximum(
            high - low,
            np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)),
        )
        atr_val = float(np.mean(tr[-atr_window:]))
        atr_pct = atr_val / float(close[-1]) if close[-1] > 0 else 0.0

        weight_raw = 0.0
        if composite_sig > 0 and math.isfinite(atr_pct) and atr_pct > 1e-5:
            weight_raw = min((risk_unit / atr_pct) * composite_sig, max_single)
            raw_weights[code] = weight_raw

        meta = meta_by_code[code]
        obs_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "signal_slow": float(sig_slow),
                "signal_fast": float(sig_fast),
                "score_raw": float(composite_sig),
                "atr_pct": float(atr_pct),
                "raw_weight": float(weight_raw),
            }
        )

    if valid_assets == 0:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_CTA_HISTORY",),
        )

    max_sleeve = (
        float(request.runtime.max_sleeve_weight)
        if getattr(request.runtime, "max_sleeve_weight", None) is not None
        else 1.0
    )
    total_risky = sum(raw_weights.values())
    final_weights: dict[str, float] = {}
    if total_risky > 1.0:
        for code, val in raw_weights.items():
            final_weights[code] = min(val / total_risky, max_single)
    else:
        for code, val in raw_weights.items():
            if val > 1e-12:
                final_weights[code] = min(val, max_single)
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

    target_rows: list[dict[str, Any]] = []
    obs_by_code = {str(r["security_code"]): r for r in obs_rows}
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
                "atr_pct": float(obs.get("atr_pct", 0.0)),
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
        rebalance_reason="cta_donchian_breakout",
        cash_target_weight=cash_target,
    )


def _replay_donchian_state(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    entry_window: int,
    exit_window: int,
) -> float:
    """O(N) stateless PIT replay of Donchian entry/exit state over history <= decision_date."""
    n = len(close)
    start = max(entry_window, exit_window)
    if n <= start:
        return 0.0
    hi_prev = (
        pd.Series(high).rolling(entry_window, min_periods=entry_window).max().shift(1).to_numpy()
    )
    lo_prev = (
        pd.Series(low).rolling(exit_window, min_periods=exit_window).min().shift(1).to_numpy()
    )
    in_pos = False
    for idx in range(start, n):
        px = float(close[idx])
        if not in_pos and px > float(hi_prev[idx]):
            in_pos = True
        elif in_pos and px < float(lo_prev[idx]):
            in_pos = False
    return 1.0 if in_pos else 0.0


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
