"""Low-volatility + signed log-R^2 trend ETF rotation (analysis_v2 ETFRotation_Beta port).

Fixes all five defects identified during the analysis_v2 audit:
1. Signed log-R^2 = sign(slope) * R^2 so smooth downtrends are penalized, not rewarded.
2. Unlisted / NaN-window ETFs are strictly dropped prior to cross-sectional ranking
   (never filled with vol=0 or score=0.5).
3. Volatility and trend windows are identically aligned on the trailing ``lookback_days`` closes.
4. Pure TargetPortfolioIntent construction compliant with AGENTS.md (no PnL/cost/stamp-duty math).
5. Deterministic tie-breaking by security_code and optional defensive-sleeve exclusion / cap.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _signed_log_r2(closes: np.ndarray) -> tuple[float, float, float] | None:
    """Return (signed_r2, slope, r2) on log(closes) over an equally spaced grid."""
    n = len(closes)
    if n < 3 or not np.all(np.isfinite(closes)) or np.any(closes <= 0.0):
        return None
    y = np.log(closes)
    x = np.arange(n, dtype=float)
    x_dm = x - x.mean()
    y_dm = y - y.mean()
    x_ss = float(np.dot(x_dm, x_dm))
    y_ss = float(np.dot(y_dm, y_dm))
    if x_ss <= 1e-15:
        return None
    if y_ss <= 1e-15:
        return 0.0, 0.0, 0.0
    cov = float(np.dot(x_dm, y_dm))
    slope = cov / x_ss
    r2 = float(max(0.0, min(1.0, (cov * cov) / (x_ss * y_ss))))
    signed_r2 = float(np.sign(slope) * r2)
    if not (np.isfinite(signed_r2) and np.isfinite(slope)):
        return None
    return signed_r2, float(slope), r2


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Rank ETFs by vol_weight * low_vol_rank + trend_weight * signed_r2_rank and select top-N."""
    signal = request.runtime.signal_config
    lookback = max(5, int(signal.get("lookback_days", 20)))
    top_n = max(1, int(signal.get("top_n", 3)))
    vol_weight = float(signal.get("vol_weight", 0.50))
    trend_weight = float(signal.get("trend_weight", 0.50))
    exclude_defensive = bool(signal.get("exclude_defensive_sleeves", False))
    require_positive_trend = bool(signal.get("require_positive_trend", False))
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 1.0))
    )
    max_sleeve = (
        float(request.runtime.max_sleeve_weight)
        if getattr(request.runtime, "max_sleeve_weight", None) is not None
        else 1.0
    )

    universe = request.data.universe()
    if exclude_defensive and "sleeve" in universe.columns:
        universe = universe.loc[
            ~universe["sleeve"].astype(str).isin({"defensive", "bond", "money"})
        ].copy()
    if universe.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_SIGNAL",
            reason_codes=("EMPTY_UNIVERSE",),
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
    need_bars = lookback + 1
    for _, meta in universe.iterrows():
        code = str(meta["security_code"])
        sub = prices.loc[prices["security_code"].astype(str).eq(code)]
        if "trade_date" in sub.columns:
            sub = sub.sort_values("trade_date", kind="mergesort")
        closes = pd.to_numeric(sub["close"], errors="coerce").dropna().astype(float)
        if len(closes) < need_bars:
            continue
        arr = closes.tail(need_bars).to_numpy(dtype=float)
        if not np.all(np.isfinite(arr)) or np.any(arr <= 0.0):
            continue
        rets = np.diff(arr) / arr[:-1]
        if len(rets) < 2 or not np.all(np.isfinite(rets)):
            continue
        vol = float(np.std(rets, ddof=1))
        trend_stats = _signed_log_r2(arr[-lookback:])
        if trend_stats is None or not np.isfinite(vol):
            continue
        signed_r2, slope, r2 = trend_stats
        if require_positive_trend and signed_r2 <= 0.0:
            continue
        rows.append(
            {
                "security_code": code,
                "sleeve": str(meta["sleeve"]),
                "tracking_index_id": str(meta["tracking_index_id"]),
                "clone_group_id": str(meta["clone_group_id"]),
                "realized_vol": vol,
                "signed_r2": signed_r2,
                "log_slope": slope,
                "r2": r2,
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
    # Strictly cross-sectional percentile ranks over valid listed ETFs only.
    obs["vol_rank"] = obs["realized_vol"].rank(ascending=False, pct=True)
    obs["trend_rank"] = obs["signed_r2"].rank(ascending=True, pct=True)
    w_sum = vol_weight + trend_weight
    if w_sum <= 1e-12:
        vw, tw = 0.5, 0.5
    else:
        vw, tw = vol_weight / w_sum, trend_weight / w_sum
    obs["score_raw"] = vw * obs["vol_rank"] + tw * obs["trend_rank"]

    selected = (
        obs.sort_values(["score_raw", "security_code"], ascending=[False, True])
        .head(top_n)
        .copy()
    )
    n_sel = len(selected)
    raw_w = min(1.0 / n_sel, max_single)
    selected["target_weight"] = float(raw_w)

    if max_sleeve < 1.0 - 1e-12:
        for sleeve_name, grp in selected.groupby("sleeve"):
            s_sum = float(grp["target_weight"].sum())
            if s_sum > max_sleeve + 1e-12:
                scale = max_sleeve / s_sum
                selected.loc[grp.index, "target_weight"] *= scale

    invested = float(selected["target_weight"].sum())
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        selected,
        observations=obs,
        status="READY",
        rebalance_reason="lowvol_signed_r2_beta_monthly",
        cash_target_weight=cash_target,
    )
