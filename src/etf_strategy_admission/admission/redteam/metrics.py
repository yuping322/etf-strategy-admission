"""Deterministic statistical, bootstrap, trade-ledger, and crisis-correlation helpers."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

import numpy as np
import numpy.typing as npt
import pandas as pd

from ...core.metrics import TRADING_DAYS_PER_YEAR
from ...core.time import SHANGHAI_TZ, normalize_shanghai_utc
from ..hashing import CASH_SENTINEL_SYMBOL, normalize_weights_frame
from .models import CrisisWindow, TradeRecord


def normalize_shanghai_dates(values: pd.Series | pd.Index) -> pd.Series:
    """Normalize dates (including UTC tz-aware timestamps) to tz-naive Asia/Shanghai midnight."""
    utc = normalize_shanghai_utc(pd.Series(values), errors="coerce")
    return utc.dt.tz_convert(SHANGHAI_TZ).dt.tz_localize(None).dt.normalize()


def _has_nonfinite(rets: pd.Series) -> bool:
    arr = pd.to_numeric(rets, errors="coerce").to_numpy(dtype=np.float64)
    return bool(np.isinf(arr).any())


def _clean_returns(rets: pd.Series) -> npt.NDArray[np.float64]:
    arr = pd.to_numeric(rets, errors="coerce").to_numpy(dtype=np.float64)
    return arr[np.isfinite(arr)]


def annualized_return(rets: pd.Series, ann_days: int = TRADING_DAYS_PER_YEAR) -> float:
    if _has_nonfinite(rets):
        return float("nan")
    clean = _clean_returns(rets)
    if len(clean) < 2:
        return 0.0
    total = float(np.prod(1.0 + clean))
    if not math.isfinite(total):
        return float("nan")
    if total <= 0.0:
        return -1.0
    years = len(clean) / float(ann_days)
    return float(total ** (1.0 / max(years, 1e-6)) - 1.0)


def annualized_sharpe(rets: pd.Series, ann_days: int = TRADING_DAYS_PER_YEAR) -> float:
    if _has_nonfinite(rets):
        return float("nan")
    clean = _clean_returns(rets)
    if len(clean) < 2:
        return 0.0
    sd = float(clean.std(ddof=1))
    if sd <= 1e-12:
        return 0.0
    return float(clean.mean() / sd * math.sqrt(ann_days))


def max_drawdown(rets: pd.Series) -> float:
    """Return positive magnitude of max drawdown (e.g., 0.12 for -12%)."""
    if _has_nonfinite(rets):
        return 1.0
    clean = _clean_returns(rets)
    if len(clean) == 0:
        return 0.0
    eq = np.cumprod(1.0 + clean)
    if (eq <= 0.0).any():
        return 1.0
    peak = np.maximum.accumulate(eq)
    return float(abs(np.min(eq / peak - 1.0)))


def calmar_ratio(rets: pd.Series, ann_days: int = TRADING_DAYS_PER_YEAR) -> float:
    cagr = annualized_return(rets, ann_days=ann_days)
    mdd = max_drawdown(rets)
    if not math.isfinite(cagr):
        return float("nan")
    return float(cagr / max(mdd, 1e-6))


def block_bootstrap_mdd(
    daily_returns: pd.Series,
    *,
    iterations: int = 1000,
    block_days: int = 20,
    seed: int = 20261222,
    quantiles: Sequence[float] = (0.95, 0.99),
) -> dict[float, float]:
    """Circular moving-block bootstrap for tail MDD quantiles (positive magnitudes)."""
    if _has_nonfinite(daily_returns):
        return {float(q): 1.0 for q in quantiles}
    clean = _clean_returns(daily_returns)
    n = len(clean)
    if n < 2:
        return {float(q): 0.0 for q in quantiles}

    b = max(1, min(int(block_days), n))
    n_blocks = int(math.ceil(n / b))
    rng = np.random.default_rng(int(seed))
    starts = rng.integers(0, n, size=(int(iterations), n_blocks))
    offsets = np.arange(b, dtype=np.int64)
    # Build (iterations, n_blocks * b) circular indices and trim to length n
    idx = (starts[:, :, None] + offsets[None, None, :]) % n
    idx_flat = idx.reshape(int(iterations), n_blocks * b)[:, :n]

    sampled = clean[idx_flat]
    log_eq = np.cumsum(np.log1p(np.clip(sampled, -0.999999, None)), axis=1)
    running_peak = np.maximum.accumulate(log_eq, axis=1)
    # Include initial equity peak of 0.0 in log space
    running_peak = np.maximum(running_peak, 0.0)
    dd = 1.0 - np.exp(log_eq - running_peak)
    mdds = np.max(dd, axis=1)

    return {float(q): float(np.quantile(mdds, float(q))) for q in quantiles}


def build_static_equal_weight_benchmark(
    prices: pd.DataFrame,
    *,
    universe: Sequence[str] | None = None,
    cost_bps_per_side: float = 5.0,
) -> pd.Series:
    """Zero-code monthly equal-weight rebalance benchmark on available universe."""
    px = prices.copy()
    px["trade_date"] = normalize_shanghai_dates(px["trade_date"]).to_numpy()
    if universe is not None:
        uni_set = {str(s) for s in universe if str(s) != CASH_SENTINEL_SYMBOL}
        px = px[px["security_code"].isin(uni_set)]
    if px.empty:
        return pd.Series(dtype=np.float64)

    close_mat = (
        px.pivot(index="trade_date", columns="security_code", values="close")
        .sort_index()
        .where(lambda f: f > 0.0)
    )
    ret_mat = close_mat.pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan)
    available = close_mat.notna()

    # Rebalance on first trading day of each month
    months = close_mat.index.to_period("M")
    rebal_mask = pd.Series(months != months.shift(1), index=close_mat.index)

    weights = pd.DataFrame(0.0, index=close_mat.index, columns=close_mat.columns)
    prev_w = np.zeros(close_mat.shape[1], dtype=np.float64)
    port_rets = np.zeros(len(close_mat), dtype=np.float64)
    cost_rate = float(cost_bps_per_side) / 10_000.0

    for i, dt in enumerate(close_mat.index):
        avail_row = available.iloc[i].to_numpy(dtype=bool)
        day_rets = np.nan_to_num(ret_mat.iloc[i].to_numpy(dtype=np.float64), nan=0.0)
        gross = float(np.dot(prev_w, day_rets))
        drifted = prev_w * (1.0 + day_rets)
        denom = float(drifted.sum())
        if denom > 1e-12:
            drifted = drifted / denom

        if bool(rebal_mask.iloc[i]) and avail_row.any():
            target = np.where(avail_row, 1.0 / float(avail_row.sum()), 0.0)
            turnover = float(np.abs(target - drifted).sum())
            cost = turnover * cost_rate
            prev_w = target
        else:
            cost = 0.0
            prev_w = drifted
        weights.iloc[i] = prev_w
        port_rets[i] = gross - cost

    return pd.Series(port_rets, index=close_mat.index, name="static_eq_bench")


def _ensure_canonical_weight_col(weights_df: pd.DataFrame) -> pd.DataFrame:
    if "target_weight" not in weights_df.columns and "weight" in weights_df.columns:
        out = weights_df.copy()
        out["target_weight"] = out["weight"]
        if "cash_target_weight" not in out.columns:
            out["cash_target_weight"] = 0.0
        return out
    return weights_df




def build_same_avg_weight_static_benchmark(
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    *,
    cost_bps_per_side: float = 5.0,
    cash_symbol: str = "511880.SH",
) -> pd.Series:
    """Zero-code monthly static benchmark using the strategy's average weights + cash_symbol."""
    norm_w = normalize_weights_frame(_ensure_canonical_weight_col(weights_df))
    if norm_w.empty or prices.empty:
        return pd.Series(dtype=np.float64)

    px = prices.copy()
    px["trade_date"] = normalize_shanghai_dates(px["trade_date"]).to_numpy()
    close_mat = (
        px.pivot(index="trade_date", columns="security_code", values="close")
        .sort_index()
        .where(lambda f: f > 0.0)
    )
    ret_mat = close_mat.pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan)

    w_df = norm_w.copy()
    w_df["date"] = normalize_shanghai_dates(w_df["date"]).to_numpy()
    first_active = w_df["date"].min()
    active_idx = close_mat.index[close_mat.index >= first_active]
    if active_idx.empty:
        return pd.Series(dtype=np.float64, name="static_same_avg_bench")

    close_active = close_mat.loc[active_idx]
    ret_active = ret_mat.loc[active_idx]
    cash_rets = (
        np.nan_to_num(ret_active[cash_symbol].to_numpy(dtype=np.float64), nan=0.0)
        if cash_symbol in ret_active.columns
        else np.zeros(len(active_idx), dtype=np.float64)
    )

    w_piv = (
        w_df.pivot(index="date", columns="symbol", values="target_weight")
        .sort_index()
        .fillna(0.0)
    )
    w_mat = (
        w_piv.reindex(w_piv.index.union(active_idx))
        .ffill()
        .reindex(active_idx)
        .fillna(0.0)
    )
    risky_cols = [
        c for c in w_mat.columns if c in close_active.columns and c != CASH_SENTINEL_SYMBOL
    ]
    if not risky_cols:
        return pd.Series(cash_rets, index=active_idx, name="static_same_avg_bench")

    avg_w = w_mat[risky_cols].mean(axis=0).clip(lower=0.0)
    if float(avg_w.sum()) <= 1e-12:
        return pd.Series(cash_rets, index=active_idx, name="static_same_avg_bench")

    target_vec = avg_w.to_numpy(dtype=np.float64)
    sub_close = close_active[risky_cols]
    sub_ret = ret_active[risky_cols]
    available = sub_close.notna()

    months = sub_close.index.to_period("M")
    rebal_mask = pd.Series(months != months.shift(1), index=sub_close.index)

    prev_w = np.zeros(len(risky_cols), dtype=np.float64)
    port_rets = np.zeros(len(sub_close), dtype=np.float64)
    cost_rate = float(cost_bps_per_side) / 10_000.0

    for i in range(len(sub_close)):
        avail_row = available.iloc[i].to_numpy(dtype=bool)
        day_rets = np.nan_to_num(sub_ret.iloc[i].to_numpy(dtype=np.float64), nan=0.0)
        cash_w = max(0.0, 1.0 - float(prev_w.sum()))
        gross = float(np.dot(prev_w, day_rets)) + cash_w * float(cash_rets[i])
        drifted = prev_w * (1.0 + day_rets)
        drifted_cash = cash_w * (1.0 + float(cash_rets[i]))
        denom = float(drifted.sum()) + drifted_cash
        if denom > 1e-12:
            drifted = drifted / denom

        if bool(rebal_mask.iloc[i]) and avail_row.any():
            eff_target = np.where(avail_row, target_vec, 0.0)
            turnover = float(np.abs(eff_target - drifted).sum())
            cost = turnover * cost_rate
            prev_w = eff_target
        else:
            cost = 0.0
            prev_w = drifted
        port_rets[i] = gross - cost

    return pd.Series(port_rets, index=sub_close.index, name="static_same_avg_bench")


def extract_roundtrip_trades(
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
) -> tuple[list[TradeRecord], pd.DataFrame]:
    """Extract contiguous non-zero position intervals per symbol and daily PnL contrib."""
    norm_w = normalize_weights_frame(_ensure_canonical_weight_col(weights_df))
    if norm_w.empty or prices.empty:
        return [], pd.DataFrame()

    px = prices.copy()
    px["trade_date"] = normalize_shanghai_dates(px["trade_date"]).to_numpy()
    close_mat = (
        px.pivot(index="trade_date", columns="security_code", values="close")
        .sort_index()
        .where(lambda f: f > 0.0)
        .ffill()
    )
    ret_mat = close_mat.pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan).fillna(0.0)

    w_df = norm_w.copy()
    w_df["date"] = normalize_shanghai_dates(w_df["date"]).to_numpy()
    w_piv = (
        w_df.pivot(index="date", columns="symbol", values="target_weight")
        .sort_index()
        .fillna(0.0)
    )
    w_mat = (
        w_piv.reindex(w_piv.index.union(close_mat.index))
        .ffill()
        .reindex(close_mat.index)
        .fillna(0.0)
    )
    common_cols = [c for c in w_mat.columns if c in ret_mat.columns and c != CASH_SENTINEL_SYMBOL]
    if not common_cols:
        return [], pd.DataFrame(index=close_mat.index)

    # T+1 execution lag: weight decided at t-1 earns return at t
    eff_w = w_mat[common_cols].shift(1).fillna(0.0)
    contrib = eff_w * ret_mat[common_cols]

    trades: list[TradeRecord] = []
    dates = close_mat.index
    for sym in common_cols:
        w_col = eff_w[sym].to_numpy(dtype=np.float64)
        c_col = contrib[sym].to_numpy(dtype=np.float64)
        in_trade = False
        start_i = 0
        for i in range(len(w_col)):
            active = w_col[i] > 1e-6
            if active and not in_trade:
                in_trade = True
                start_i = i
            elif not active and in_trade:
                seg_w = w_col[start_i:i]
                seg_c = c_col[start_i:i]
                trades.append(
                    TradeRecord(
                        symbol=str(sym),
                        entry_date=str(dates[start_i].date()),
                        exit_date=str(dates[i - 1].date()),
                        holding_days=i - start_i,
                        avg_weight=float(np.mean(seg_w)),
                        pnl_contrib=float(np.sum(seg_c)),
                    )
                )
                in_trade = False
        if in_trade:
            seg_w = w_col[start_i:]
            seg_c = c_col[start_i:]
            trades.append(
                TradeRecord(
                    symbol=str(sym),
                    entry_date=str(dates[start_i].date()),
                    exit_date=str(dates[-1].date()),
                    holding_days=len(w_col) - start_i,
                    avg_weight=float(np.mean(seg_w)),
                    pnl_contrib=float(np.sum(seg_c)),
                )
            )

    trades.sort(key=lambda t: t.pnl_contrib, reverse=True)
    return trades, contrib


def compute_ex_top_k_stats(
    daily_returns: pd.Series,
    trades: Sequence[TradeRecord],
    contrib_df: pd.DataFrame,
    *,
    top_k: int = 2,
    ann_days: int = TRADING_DAYS_PER_YEAR,
) -> dict[str, float]:
    """Remove top-K winning round-trip trades and compute residual return & t-stat."""
    adjusted = daily_returns.copy().astype(float)
    if not adjusted.empty and not contrib_df.empty and trades:
        winning_trades = [t for t in trades if t.pnl_contrib > 0.0]
        top_trades = sorted(
            winning_trades, key=lambda t: t.pnl_contrib, reverse=True
        )[: max(0, top_k)]
        for tr in top_trades:
            if tr.symbol in contrib_df.columns:
                mask = (contrib_df.index >= pd.Timestamp(tr.entry_date)) & (
                    contrib_df.index <= pd.Timestamp(tr.exit_date)
                )
                sub = contrib_df.loc[mask, tr.symbol].reindex(adjusted.index).fillna(0.0)
                adjusted = adjusted - sub

    if _has_nonfinite(adjusted):
        return {"ex_top_k_ann_return": float("nan"), "ex_top_k_tstat": float("nan")}
    clean = _clean_returns(adjusted)
    n = len(clean)
    if n < 5:
        return {"ex_top_k_ann_return": 0.0, "ex_top_k_tstat": 0.0}
    mu = float(clean.mean())
    sd = float(clean.std(ddof=1))
    tstat = float(mu / (sd / math.sqrt(n))) if sd > 1e-12 else 0.0
    ann_ret = annualized_return(adjusted, ann_days=ann_days)
    return {"ex_top_k_ann_return": float(ann_ret), "ex_top_k_tstat": float(tstat)}


def crisis_correlation(
    portfolio_returns: pd.Series,
    market_returns: pd.Series,
    crisis_windows: Sequence[CrisisWindow],
) -> float:
    """Compute portfolio-vs-market correlation across crisis windows."""
    aligned = pd.concat(
        [portfolio_returns.rename("p"), market_returns.rename("m")], axis=1
    ).dropna()
    if len(aligned) < 10:
        return 0.0
    if _has_nonfinite(aligned["p"]) or _has_nonfinite(aligned["m"]):
        return float("nan")

    mask = pd.Series(False, index=aligned.index)
    for win in crisis_windows:
        mask |= (aligned.index >= pd.Timestamp(win.start)) & (
            aligned.index <= pd.Timestamp(win.end)
        )
    sub = aligned.loc[mask]
    if len(sub) < 15:
        # Fallback to market stress days (bottom 20% market returns) for short synthetic windows
        cutoff = float(aligned["m"].quantile(0.20))
        sub = aligned.loc[aligned["m"] <= cutoff]
    if len(sub) < 5:
        return 0.0
    p_std = float(sub["p"].std(ddof=1))
    m_std = float(sub["m"].std(ddof=1))
    if p_std <= 1e-12 or m_std <= 1e-12:
        return 0.0
    corr = float(sub["p"].corr(sub["m"]))
    return corr if math.isfinite(corr) else 0.0


DEFAULT_CORE_BASELINE_WEIGHTS: dict[str, dict[str, float]] = {
    "STEADY_2": {"510300.SH": 0.25, "511010.SH": 0.55, "518880.SH": 0.20},
    "GROWTH_1": {"510300.SH": 0.60, "511010.SH": 0.25, "518880.SH": 0.15},
}


def build_core_baseline_returns(
    prices: pd.DataFrame,
    *,
    baseline_weights: Mapping[str, Mapping[str, float]] | None = None,
    cost_bps_per_side: float = 5.0,
    cash_symbol: str = "511880.SH",
) -> dict[str, pd.Series]:
    """Build canonical monthly-rebalanced core baseline return series (STEADY_2 / GROWTH_1)."""
    specs = baseline_weights if baseline_weights is not None else DEFAULT_CORE_BASELINE_WEIGHTS
    if prices.empty:
        return {}
    px = prices.copy()
    px["trade_date"] = normalize_shanghai_dates(px["trade_date"]).to_numpy()
    close_mat = (
        px.pivot(index="trade_date", columns="security_code", values="close")
        .sort_index()
        .where(lambda f: f > 0.0)
    )
    if close_mat.empty:
        return {}
    ret_mat = close_mat.pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan)
    cash_rets = (
        np.nan_to_num(ret_mat[cash_symbol].to_numpy(dtype=np.float64), nan=0.0)
        if cash_symbol in ret_mat.columns
        else np.zeros(len(close_mat), dtype=np.float64)
    )
    months = close_mat.index.to_period("M")
    rebal_mask = pd.Series(months != months.shift(1), index=close_mat.index)
    cost_rate = float(cost_bps_per_side) / 10_000.0

    out: dict[str, pd.Series] = {}
    for bname, w_map in specs.items():
        cols = [sym for sym in w_map if sym in close_mat.columns]
        if not cols:
            continue
        target_vec = np.array([max(0.0, float(w_map[c])) for c in cols], dtype=np.float64)
        sub_close = close_mat[cols]
        sub_ret = ret_mat[cols]
        available = sub_close.notna()

        prev_w = np.zeros(len(cols), dtype=np.float64)
        port_rets = np.zeros(len(sub_close), dtype=np.float64)
        for i in range(len(sub_close)):
            avail_row = available.iloc[i].to_numpy(dtype=bool)
            day_rets = np.nan_to_num(sub_ret.iloc[i].to_numpy(dtype=np.float64), nan=0.0)
            cash_w = max(0.0, 1.0 - float(prev_w.sum()))
            gross = float(np.dot(prev_w, day_rets)) + cash_w * float(cash_rets[i])
            drifted = prev_w * (1.0 + day_rets)
            drifted_cash = cash_w * (1.0 + float(cash_rets[i]))
            denom = float(drifted.sum()) + drifted_cash
            if denom > 1e-12:
                drifted = drifted / denom
            if bool(rebal_mask.iloc[i]) and avail_row.any():
                eff_target = np.where(avail_row, target_vec, 0.0)
                if eff_target.sum() > 1e-12:
                    scale = min(1.0, float(target_vec.sum())) / float(eff_target.sum())
                    eff_target = eff_target * scale
                turnover = float(np.abs(eff_target - drifted).sum())
                cost = turnover * cost_rate
                prev_w = eff_target
            else:
                cost = 0.0
                prev_w = drifted
            port_rets[i] = gross - cost
        out[str(bname)] = pd.Series(port_rets, index=sub_close.index, name=str(bname))
    return out
