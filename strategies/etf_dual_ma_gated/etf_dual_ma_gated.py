"""Dual-MA trend-gated ETF momentum rotation with defensive bond parking.

Clean, honestly-named port of analysis_v2 ``ETFTimingGated_D1Adx`` (whose actual code
implements a CSI 300 dual-moving-average gate ``close > MA60 and MA20 > MA60``, not ADX).
Zero external macro dependencies (pure OHLCV), with explicit defensive parking (e.g.
``511010.SH`` treasury bond ETF) during risk-off regimes to avoid idle cash drag and
shorten worst-case underwater duration.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _code_aliases(code: str) -> set[str]:
    clean = str(code).strip().upper()
    aliases = {clean}
    if clean.endswith(".XSHG"):
        aliases.add(clean[:-5] + ".SH")
    elif clean.endswith(".SH"):
        aliases.add(clean[:-3] + ".XSHG")
    elif clean.endswith(".XSHE"):
        aliases.add(clean[:-5] + ".SZ")
    elif clean.endswith(".SZ"):
        aliases.add(clean[:-3] + ".XSHE")
    return aliases


def _load_reference_closes(request: StrategyRequest, reference_security: str, fallback_etf: str) -> pd.Series:
    """Load trailing close series for the reference index (or fallback ETF in fixture mode)."""
    aliases = _code_aliases(reference_security)
    try:
        idx_df = request.data.dataset("index_market_daily")
    except KeyError:
        idx_df = pd.DataFrame()
    if not idx_df.empty and {"security_code", "close"}.issubset(idx_df.columns):
        sub = idx_df.loc[
            idx_df["security_code"].astype(str).str.strip().str.upper().isin(aliases)
        ].copy()
        if not sub.empty:
            if "trade_date" in sub.columns:
                sub = sub.sort_values("trade_date", kind="mergesort")
            return pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)

    # Fallback to liquid proxy ETF (e.g. 510300.SH) when index_market_daily is absent
    if fallback_etf:
        px = request.data.history([fallback_etf], fields=["close"])
        if not px.empty:
            sub = px.loc[px["security_code"].astype(str).isin(_code_aliases(fallback_etf))].copy()
            if "trade_date" in sub.columns:
                sub = sub.sort_values("trade_date", kind="mergesort")
            return pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)
    return pd.Series(dtype=float)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Gate monthly Top-N momentum rotation with dual-MA trend filter and bond parking."""
    signal = request.runtime.signal_config
    mom_window = max(5, int(signal.get("momentum_window", 20)))
    fast_ma = max(5, int(signal.get("fast_ma_window", 20)))
    slow_ma = max(fast_ma + 1, int(signal.get("slow_ma_window", 60)))
    top_n = max(1, int(signal.get("top_n", 3)))
    reference_security = str(signal.get("reference_security", "000300.SH")).strip()
    fallback_etf = str(signal.get("fallback_reference_etf", "510300.SH")).strip()
    defensive_code = str(signal.get("defensive_parking_code", "511010.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 1.0))
    )

    universe = request.data.universe()
    if universe.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("EMPTY_UNIVERSE",),
        )

    ref_closes = _load_reference_closes(request, reference_security, fallback_etf)
    if len(ref_closes) < slow_ma:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_REFERENCE_HISTORY",),
        )

    arr = ref_closes.tail(slow_ma).to_numpy(dtype=float)
    if not np.all(np.isfinite(arr)) or np.any(arr <= 0.0):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("INVALID_REFERENCE_PRICES",),
        )

    last_close = float(arr[-1])
    ma_fast = float(np.mean(arr[-fast_ma:]))
    ma_slow = float(np.mean(arr[-slow_ma:]))
    risk_on = bool(last_close > ma_slow and ma_fast > ma_slow)

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    obs_meta = {
        "reference_security": reference_security,
        "ref_close": last_close,
        "ref_ma_fast": ma_fast,
        "ref_ma_slow": ma_slow,
        "gate_state": "RISK_ON" if risk_on else "RISK_OFF",
    }

    if not risk_on:
        if defensive_code and defensive_code in meta_by_code:
            px_def = request.data.history([defensive_code], fields=["close"])
            valid_def = (
                not px_def.empty
                and pd.to_numeric(px_def["close"], errors="coerce").dropna().gt(0).any()
            )
            if valid_def:
                meta = meta_by_code[defensive_code]
                w = min(1.0, max_single)
                target = pd.DataFrame(
                    [
                        {
                            "security_code": defensive_code,
                            "sleeve": str(meta["sleeve"]),
                            "tracking_index_id": str(meta["tracking_index_id"]),
                            "clone_group_id": str(meta["clone_group_id"]),
                            "score_raw": 1.0,
                            "target_weight": w,
                            **obs_meta,
                        }
                    ]
                )
                cash_target = max(0.0, 1.0 - w) if w < 1.0 - 1e-12 else None
                return make_target_portfolio(
                    request,
                    target,
                    observations=target,
                    status="READY",
                    rebalance_reason="dual_ma_risk_off_defensive_park",
                    cash_target_weight=cash_target,
                )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame([{"security_code": sorted(meta_by_code)[0], **obs_meta}]),
            status="NO_SIGNAL",
            rebalance_reason="dual_ma_risk_off_cash",
            reason_codes=("DUAL_MA_RISK_OFF",),
        )

    prices = request.data.history(universe["security_code"].astype(str), fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    rows: list[dict[str, object]] = []
    need_bars = mom_window + 1
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        closes = pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)
        if len(closes) < need_bars:
            continue
        c0 = float(closes.iloc[-need_bars])
        c1 = float(closes.iloc[-1])
        if not (np.isfinite(c0) and np.isfinite(c1) and c0 > 0.0 and c1 > 0.0):
            continue
        mom = c1 / c0 - 1.0
        rows.append(
            {
                "security_code": code,
                "sleeve": str(meta["sleeve"]),
                "tracking_index_id": str(meta["tracking_index_id"]),
                "clone_group_id": str(meta["clone_group_id"]),
                "score_raw": float(mom),
                **obs_meta,
            }
        )

    if not rows:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("INSUFFICIENT_VALID_CANDIDATES",),
        )

    obs = pd.DataFrame(rows)
    selected = (
        obs.sort_values(["score_raw", "security_code"], ascending=[False, True])
        .head(top_n)
        .copy()
    )
    w = min(1.0 / len(selected), max_single)
    selected["target_weight"] = float(w)
    invested = float(selected["target_weight"].sum())
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        selected,
        observations=obs,
        status="READY",
        rebalance_reason="dual_ma_risk_on_momentum",
        cash_target_weight=cash_target,
    )
