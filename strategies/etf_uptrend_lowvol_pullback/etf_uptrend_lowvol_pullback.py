"""ETF Structural Uptrend Low-Downside-Vol Pullback Rotation (v1).

Orthogonal cross-asset factor strategy verified on 2018-2026 real A-share/QDII/Commodity/CGB data:
1. Structural Uptrend Gate: close > MA(120) and 5d return < +5% (anti-chase filter).
2. Orthogonal 3-Pillar Score:
   - 50% Lowest 60d downside semivariance (defensive quality)
   - 25% Lowest 5d return (short-term pullback mean-reversion inside structural uptrend)
   - 25% Highest 120d Sharpe ratio (persistent risk-adjusted trend)
3. Cross-Sleeve Diversification: at most ``max_per_sleeve`` (default 2) picks per economic sleeve,
   selecting up to ``top_k`` (default 5) risky ETFs weighted by inverse downside volatility.
4. PIT Covariance Volatility-Target Bond Overlay: scales risky weights to ``target_vol`` (default
   8% annualized) using strictly trailing ``vol_cov_window`` (20d) returns and parks residual +
   ``bond_floor`` (25%) budget in 5Y China Treasury Bond (``511010.SH``) if tradable, else cash.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)

DEFAULT_DEFENSIVE_CODE = "511010.SH"
EXCLUDED_RISKY_CODES = {"511010.SH", "511260.SH", "511880.SH"}


def _has_valid_price(prices: pd.DataFrame, code: str) -> bool:
    if prices.empty or "security_code" not in prices.columns or "close" not in prices.columns:
        return False
    sub = prices.loc[prices["security_code"].astype(str).eq(code), "close"]
    if sub.empty:
        return False
    vals = pd.to_numeric(sub, errors="coerce").to_numpy(dtype=float)
    return bool(np.any(np.isfinite(vals) & (vals > 0.0)))


def _sleeve_bucket(code: str, meta_row: dict[str, object]) -> str:
    raw = str(meta_row.get("sleeve", "") or "").strip().lower()
    if raw:
        return raw
    if code.startswith("513"):
        return "diversifier"
    if code.startswith("518") or code in {"159985.SZ", "159980.SZ", "159981.SZ"}:
        return "commodity"
    return "broad_style"


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    signal = request.runtime.signal_config
    ma_window = int(signal.get("trend_ma_window", 120))
    dvol_window = int(signal.get("downside_vol_window", 60))
    pullback_window = int(signal.get("pullback_window", 5))
    max_5d_ret = float(signal.get("max_5d_return", 0.05))
    sharpe_window = int(signal.get("sharpe_window", 120))
    top_k = max(1, int(signal.get("top_k", 5)))
    max_per_sleeve = max(1, int(signal.get("max_per_sleeve", 2)))
    bond_floor = float(np.clip(float(signal.get("bond_floor", 0.25)), 0.0, 0.90))
    target_vol = float(signal.get("target_vol", 0.08))
    cov_window = max(10, int(signal.get("vol_cov_window", 20)))
    max_stale_days = int(signal.get("max_stale_calendar_days", 15))
    max_risky_single = float(signal.get("max_risky_single_weight", 0.30))
    defensive_code = str(signal.get("defensive_code", DEFAULT_DEFENSIVE_CODE))

    universe = request.data.universe().copy()
    if universe.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("EMPTY_UNIVERSE",),
        )

    codes = sorted(universe["security_code"].astype(str).unique().tolist())
    meta_by_code = {
        str(row["security_code"]): row for row in universe.to_dict(orient="records")
    }

    prices = request.data.history(codes, fields=["close"])
    if prices.empty or "trade_date" not in prices.columns or "close" not in prices.columns:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_PRICE_HISTORY",),
        )

    as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()
    min_bars = max(ma_window, dvol_window + 1, sharpe_window + 1, pullback_window + 1)

    metrics_rows: list[dict[str, object]] = []
    ret_map: dict[str, pd.Series] = {}

    for code in codes:
        if code in EXCLUDED_RISKY_CODES or code == defensive_code:
            continue
        sub = (
            prices.loc[prices["security_code"].astype(str).eq(code), ["trade_date", "close"]]
            .dropna(subset=["trade_date", "close"])
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
        )
        if len(sub) < min_bars:
            continue
        raw_latest = pd.Timestamp(sub["trade_date"].iloc[-1])
        if pd.isna(raw_latest):
            continue
        if raw_latest.tzinfo is not None:
            raw_latest = raw_latest.tz_convert("Asia/Shanghai").tz_localize(None)
        if int((as_of_ts - raw_latest.normalize()).days) > max_stale_days:
            continue

        closes = pd.to_numeric(sub["close"], errors="coerce").to_numpy(dtype=float)
        if not np.isfinite(closes).all() or np.any(closes <= 0.0):
            continue

        cur_close = float(closes[-1])
        ma_val = float(np.mean(closes[-ma_window:]))
        if not math.isfinite(ma_val) or ma_val <= 0.0 or cur_close <= ma_val:
            continue

        ret_5d = float(cur_close / closes[-(pullback_window + 1)] - 1.0)
        if not math.isfinite(ret_5d) or ret_5d >= max_5d_ret:
            continue

        rets_all = np.diff(closes) / closes[:-1]
        if not np.isfinite(rets_all).all():
            continue

        d_tail = rets_all[-dvol_window:]
        neg_tail = np.minimum(d_tail, 0.0)
        dvol = float(math.sqrt(float(np.mean(neg_tail**2))) * math.sqrt(243.0))
        if not math.isfinite(dvol) or dvol <= 1e-6:
            continue

        s_tail = rets_all[-sharpe_window:]
        s_std = float(np.std(s_tail, ddof=1))
        sharpe_120 = (
            float((np.mean(s_tail) / s_std) * math.sqrt(243.0))
            if (math.isfinite(s_std) and s_std > 1e-6)
            else 0.0
        )

        # Store trailing returns indexed by normalized naive trade_date for PIT covariance
        dt_idx = pd.to_datetime(sub["trade_date"], errors="coerce")
        if dt_idx.dt.tz is not None:
            dt_idx = dt_idx.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
        s_px = pd.Series(closes, index=dt_idx.dt.normalize())
        ret_map[code] = s_px.pct_change().dropna().tail(cov_window + 5)

        metrics_rows.append(
            {
                "security_code": code,
                "sleeve": _sleeve_bucket(code, meta_by_code.get(code, {})),
                "dvol60": dvol,
                "ret5": ret_5d,
                "sharpe120": sharpe_120,
            }
        )

    weights: dict[str, float] = {}
    score_by_code: dict[str, float] = {}
    risky_budget = 1.0 - bond_floor
    obs_df = pd.DataFrame(metrics_rows)

    if not obs_df.empty:
        obs_df["rank_dvol"] = (-obs_df["dvol60"].astype(float)).rank(pct=True)
        obs_df["rank_pullback"] = (-obs_df["ret5"].astype(float)).rank(pct=True)
        obs_df["rank_sharpe"] = obs_df["sharpe120"].astype(float).rank(pct=True)
        obs_df["score_raw"] = (
            0.50 * obs_df["rank_dvol"]
            + 0.25 * obs_df["rank_pullback"]
            + 0.25 * obs_df["rank_sharpe"]
        )
        obs_df = obs_df.sort_values(
            ["score_raw", "security_code"], ascending=[False, True]
        ).reset_index(drop=True)
        score_by_code = {
            str(r.security_code): float(r.score_raw) for r in obs_df.itertuples(index=False)
        }

        picks: list[tuple[str, float]] = []
        sleeve_counts: dict[str, int] = {}
        for row in obs_df.itertuples(index=False):
            sl = str(row.sleeve)
            if sleeve_counts.get(sl, 0) >= max_per_sleeve:
                continue
            picks.append((str(row.security_code), float(row.dvol60)))
            sleeve_counts[sl] = sleeve_counts.get(sl, 0) + 1
            if len(picks) >= top_k:
                break

        if picks:
            fill = min(1.0, len(picks) / float(top_k))
            inv_v = np.array([1.0 / max(dv, 0.05) for _, dv in picks], dtype=float)
            inv_v = inv_v / float(inv_v.sum())
            raw_w = inv_v * (risky_budget * fill)
            pick_codes = [c for c, _ in picks]

            # PIT portfolio-level vol-target scaling via trailing 20d covariance
            scale = 1.0
            if target_vol > 0.0:
                ret_df = pd.DataFrame({c: ret_map[c] for c in pick_codes}).dropna().tail(cov_window)
                if len(ret_df) >= 10:
                    cov = ret_df.cov().to_numpy(dtype=float) * 243.0
                    var_p = float(raw_w @ cov @ raw_w)
                    if math.isfinite(var_p) and var_p > 1e-10:
                        est_vol = math.sqrt(var_p)
                        scale = min(1.0, target_vol / max(est_vol, 1e-4))

            for c, wv in zip(pick_codes, raw_w, strict=True):
                val = float(wv * scale)
                if math.isfinite(val) and val > 1e-9:
                    weights[c] = val

    # Cap individual risky ETF weights, then park residual budget in defensive bond (or cash)
    max_single = float(request.runtime.max_single_etf_weight)
    risky_cap = min(max_single, max_risky_single)
    for c in list(weights):
        weights[c] = min(weights[c], risky_cap)

    invested_risky = float(sum(weights.values()))
    rem_budget = max(0.0, 1.0 - invested_risky)
    if (
        rem_budget > 1e-9
        and defensive_code in meta_by_code
        and _has_valid_price(prices, defensive_code)
    ):
        bond_w = min(rem_budget, max_single)
        if bond_w > 1e-9:
            weights[defensive_code] = weights.get(defensive_code, 0.0) + bond_w

    total_w = float(sum(weights.values()))
    if total_w > 1.0 + 1e-9:
        for c in weights:
            weights[c] /= total_w
        total_w = 1.0
    cash_weight = max(0.0, 1.0 - total_w)

    target_rows: list[dict[str, object]] = []
    for code, w in sorted(weights.items()):
        if w <= 1e-9:
            continue
        meta = meta_by_code.get(code, {})
        target_rows.append(
            {
                "security_code": code,
                "sleeve": str(meta.get("sleeve", "broad_style")),
                "tracking_index_id": str(meta.get("tracking_index_id", "")),
                "clone_group_id": str(meta.get("clone_group_id", "")),
                "score_raw": float(score_by_code.get(code, 0.0)),
                "target_weight": float(w),
            }
        )

    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=obs_df,
        rebalance_reason="uptrend_lowvol_pullback_rebalance",
        status="READY",
        cash_target_weight=cash_weight if cash_weight > 0.0 else None,
    )
