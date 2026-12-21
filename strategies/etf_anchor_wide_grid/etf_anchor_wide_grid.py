"""Mean-Anchor Z-Score & Wide-Step Long-Hold ETF Grid strategy (v1) for etf-strategy-admission.

Zero external dependencies beyond stdlib, numpy, pandas, and etf_strategy_admission.strategy_api.
Implements two purely causal, non-martingale ETF grid sleeves with idle-cash parking:
  - ``ema_z_grid``: EMA(span) + rolling std Z-score continuous target weight with [w_min, w_max]
    guardrails (validated Tier-1 core on 512890.SH / 510880.SH).
  - ``wide_step_grid``: Symmetric fixed-slice wide-step anchor state machine replayed causally over
    HFQ close history with [w_min, w_max] guardrails and zero forced resets (validated Tier-2
    satellite on 512880.SH).
Idle risk budget is parked in a configured cash/short-bond ETF (default ``511880.SH``).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)

DEFAULT_ASSET_CONFIGS: dict[str, dict[str, Any]] = {
    "512890.SH": {
        "rule": "ema_z_grid",
        "sleeve_budget": 0.70,
        "span": 120,
        "w_base": 0.60,
        "slope": 0.18,
        "w_min": 0.10,
        "w_max": 0.95,
        "z_clip": 3.0,
    },
    "512880.SH": {
        "rule": "wide_step_grid",
        "sleeve_budget": 0.30,
        "step_pct": 0.08,
        "init_wt": 0.50,
        "slice_wt": 0.15,
        "w_min": 0.20,
        "w_max": 0.95,
        "warmup": 120,
    },
}


def compute_ema_z_grid_weight(
    close: pd.Series,
    *,
    span: int = 120,
    w_base: float = 0.60,
    slope: float = 0.18,
    w_min: float = 0.10,
    w_max: float = 0.95,
    z_clip: float = 3.0,
) -> tuple[float, float, float]:
    """Compute causal EMA Z-score target weight in [w_min, w_max].

    Returns ``(target_weight, z_score, ema_last)``.
    """
    if close.empty:
        return float(np.clip(w_base, w_min, w_max)), 0.0, float("nan")
    s_cl = pd.to_numeric(close, errors="coerce").astype(float)
    ema = s_cl.ewm(span=max(2, int(span)), adjust=False).mean()
    min_p = min(60, max(2, int(span)))
    sd = s_cl.rolling(max(2, int(span)), min_periods=min_p).std().replace(0.0, np.nan)
    ema_last = float(ema.iloc[-1])
    sd_last = float(sd.iloc[-1]) if pd.notna(sd.iloc[-1]) else float("nan")
    cl_last = float(s_cl.iloc[-1])
    if not (
        math.isfinite(cl_last)
        and math.isfinite(ema_last)
        and math.isfinite(sd_last)
        and sd_last > 0.0
    ):
        return float(np.clip(w_base, w_min, w_max)), 0.0, ema_last
    z_val = float(np.clip((cl_last - ema_last) / sd_last, -abs(z_clip), abs(z_clip)))
    w_tgt = float(np.clip(w_base - slope * z_val, w_min, w_max))
    return w_tgt, z_val, ema_last


def compute_wide_step_grid_weight(
    close: pd.Series,
    *,
    step_pct: float = 0.08,
    init_wt: float = 0.50,
    slice_wt: float = 0.15,
    w_min: float = 0.20,
    w_max: float = 0.95,
    warmup: int = 120,
) -> tuple[float, float, int]:
    """Deterministically replay causal fixed-slice wide-step grid on close history.

    Returns ``(target_weight, current_anchor, trigger_count)``.
    """
    vals = pd.to_numeric(close, errors="coerce").to_numpy(dtype=float)
    n = len(vals)
    if n == 0:
        return float(np.clip(init_wt, w_min, w_max)), float("nan"), 0
    start_idx = min(max(0, int(warmup)), n - 1)
    anchor = float(vals[start_idx])
    w = float(np.clip(init_wt, w_min, w_max))
    if not (math.isfinite(anchor) and anchor > 0.0):
        return w, anchor, 0

    step = max(1e-4, float(step_pct))
    slc = max(0.0, float(slice_wt))
    triggers = 0
    for i in range(start_idx + 1, n):
        px = float(vals[i])
        if not (math.isfinite(px) and px > 0.0):
            continue
        chg = px / anchor - 1.0
        if chg >= step and w > w_min + 1e-6:
            w = max(w_min, w - slc)
            anchor = px
            triggers += 1
        elif chg <= -step and w < w_max - 1e-6:
            w = min(w_max, w + slc)
            anchor = px
            triggers += 1
    return float(np.clip(w, w_min, w_max)), anchor, triggers


def _extract_close_series(prices: pd.DataFrame, code: str) -> pd.Series:
    sub = prices.loc[prices["security_code"].astype(str).eq(code)].copy()
    if sub.empty or "close" not in sub.columns:
        return pd.Series(dtype=float)
    sub["trade_date"] = pd.to_datetime(sub["trade_date"])
    sub = sub.sort_values("trade_date", kind="mergesort").drop_duplicates(
        subset=["trade_date"], keep="last"
    )
    cl = pd.to_numeric(sub["close"], errors="coerce").astype(float)
    mask = np.isfinite(cl.to_numpy(dtype=float)) & (cl.to_numpy(dtype=float) > 0.0)
    sub = sub.loc[mask]
    if sub.empty:
        return pd.Series(dtype=float)
    return pd.Series(
        pd.to_numeric(sub["close"], errors="coerce").to_numpy(dtype=float),
        index=pd.DatetimeIndex(sub["trade_date"]),
        dtype=float,
    )


def _normalize_asset_configs(raw: object) -> dict[str, dict[str, Any]]:
    if isinstance(raw, Mapping) and raw:
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            if isinstance(v, Mapping):
                out[str(k).strip()] = {str(ck): cv for ck, cv in v.items()}
        if out:
            return out
    return {k: dict(v) for k, v in DEFAULT_ASSET_CONFIGS.items()}


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Build target portfolio intent for mean-anchor & wide-step long-hold ETF grids."""
    signal = request.runtime.signal_config
    asset_configs = _normalize_asset_configs(signal.get("asset_configs"))
    deadband = max(0.0, float(signal.get("deadband", 0.10)))
    default_min_bars = max(5, int(signal.get("min_history_bars", 60)))
    cash_code = str(signal.get("cash_security_code", "511880.SH")).strip()
    renormalize_missing = bool(signal.get("renormalize_missing_sleeves", False))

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
    configured_codes = sorted(asset_configs)
    active_codes = [c for c in configured_codes if c in meta_by_code]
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

    prices = request.data.history(fetch_codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    raw_sleeve_weights: dict[str, float] = {}
    sleeve_budgets: dict[str, float] = {}
    obs_rows: list[dict[str, Any]] = []

    for code in active_codes:
        cfg = asset_configs[code]
        rule = str(cfg.get("rule", "ema_z_grid")).strip()
        budget = max(0.0, float(cfg.get("sleeve_budget", 1.0 / len(configured_codes))))
        close_s = _extract_close_series(prices, code)

        if rule == "ema_z_grid":
            span = max(2, int(cfg.get("span", 120)))
            req_bars = max(int(cfg.get("min_history_bars", min(60, span))), 2)
            if len(close_s) < req_bars:
                continue
            w_local, z_val, ema_val = compute_ema_z_grid_weight(
                close_s,
                span=span,
                w_base=float(cfg.get("w_base", 0.60)),
                slope=float(cfg.get("slope", 0.18)),
                w_min=float(cfg.get("w_min", 0.10)),
                w_max=float(cfg.get("w_max", 0.95)),
                z_clip=float(cfg.get("z_clip", 3.0)),
            )
            raw_sleeve_weights[code] = w_local
            sleeve_budgets[code] = budget
            obs_rows.append(
                {
                    "security_code": code,
                    "rule": rule,
                    "sleeve_budget": budget,
                    "close": float(close_s.iloc[-1]),
                    "anchor": ema_val,
                    "z_score": z_val,
                    "local_target_weight": w_local,
                    "triggers": 0,
                    "score_raw": float(budget * w_local),
                }
            )
        elif rule == "wide_step_grid":
            warmup = max(1, int(cfg.get("warmup", 120)))
            req_bars = max(int(cfg.get("min_history_bars", warmup + 1)), default_min_bars)
            if len(close_s) < req_bars:
                continue
            w_local, anchor_val, triggers = compute_wide_step_grid_weight(
                close_s,
                step_pct=float(cfg.get("step_pct", 0.08)),
                init_wt=float(cfg.get("init_wt", 0.50)),
                slice_wt=float(cfg.get("slice_wt", 0.15)),
                w_min=float(cfg.get("w_min", 0.20)),
                w_max=float(cfg.get("w_max", 0.95)),
                warmup=warmup,
            )
            raw_sleeve_weights[code] = w_local
            sleeve_budgets[code] = budget
            obs_rows.append(
                {
                    "security_code": code,
                    "rule": rule,
                    "sleeve_budget": budget,
                    "close": float(close_s.iloc[-1]),
                    "anchor": anchor_val,
                    "z_score": float("nan"),
                    "local_target_weight": w_local,
                    "triggers": int(triggers),
                    "score_raw": float(budget * w_local),
                }
            )
        else:
            raise ValueError(f"Unsupported grid rule '{rule}' for {code}")

    if not raw_sleeve_weights:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(obs_rows),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_ASSET_HISTORY",),
        )

    risk_budget_cfg = getattr(request.runtime, "risk_budget", None)
    max_total = (
        float(risk_budget_cfg.get("max_total_exposure", 1.0))
        if isinstance(risk_budget_cfg, Mapping)
        else 1.0
    )
    max_total = max(0.0, min(1.0, max_total))

    active_budget_sum = sum(sleeve_budgets.values())
    if renormalize_missing and active_budget_sum > 0.0:
        budget_scale = max_total / active_budget_sum
    elif active_budget_sum > max_total and active_budget_sum > 0.0:
        budget_scale = max_total / active_budget_sum
    else:
        budget_scale = 1.0

    target_weights: dict[str, float] = {}
    for code, w_local in raw_sleeve_weights.items():
        w = float(sleeve_budgets[code] * budget_scale * w_local)
        if w > 1e-12:
            target_weights[code] = w

    risk_sum = sum(target_weights.values())
    if risk_sum > max_total and risk_sum > 0.0:
        shrink = max_total / risk_sum
        target_weights = {c: w * shrink for c, w in target_weights.items()}
        risk_sum = sum(target_weights.values())

    if cash_code and cash_code in meta_by_code:
        cash_w = max(0.0, max_total - risk_sum)
        if cash_w > 1e-12:
            target_weights[cash_code] = cash_w

    # Deadband check against live portfolio_state to avoid churning tiny drifts
    p_state = getattr(request, "portfolio_state", None)
    if p_state is not None and getattr(p_state, "positions", None) and deadband > 0.0:
        nav = float(getattr(p_state, "nav", 0.0) or 0.0)
        if nav > 0.0:
            max_drift = 0.0
            check_codes = set(raw_sleeve_weights) | (
                set(p_state.positions) - ({cash_code} if cash_code else set())
            )
            for c in check_codes:
                pos = p_state.positions.get(c)
                cur_w = float(getattr(pos, "market_value", 0.0) / nav) if pos is not None else 0.0
                tgt_w = float(target_weights.get(c, 0.0))
                max_drift = max(max_drift, abs(tgt_w - cur_w))
            if max_drift < deadband:
                return make_target_portfolio(
                    request,
                    pd.DataFrame(),
                    observations=pd.DataFrame(obs_rows),
                    status="NO_REBALANCE",
                    reason_codes=("WITHIN_REBALANCE_BUFFER",),
                )

    target_rows: list[dict[str, Any]] = []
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

    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="anchor_wide_grid_v1_signal_update",
    )
