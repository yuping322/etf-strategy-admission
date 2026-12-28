"""Reusable portfolio construction, risk-overlay, and meta-allocation components.

All functions in this module are strictly stateless and point-in-time safe:
they operate only on inputs already known at the decision timestamp.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd

from ..core.metrics import ASHARE_TRADING_DAYS_PER_YEAR


def apply_rank_hysteresis(
    scores: Mapping[str, float] | pd.Series,
    prev_holdings: Sequence[str],
    *,
    top_k: int = 2,
    buffer_rank: int = 4,
    min_score: float | None = 0.0,
) -> list[str]:
    """Select top-K securities with a rank hysteresis (no-trade) buffer.

    Existing holdings are retained as long as they remain within ``buffer_rank``
    and satisfy ``score > min_score`` (when ``min_score`` is set). Remaining
    slots are filled by the highest-ranked eligible newcomers.
    """
    if top_k <= 0:
        return []
    eff_buffer = max(top_k, int(buffer_rank))

    clean_items: list[tuple[str, float]] = []
    items = scores.items() if isinstance(scores, Mapping) else scores.items()
    for code, raw_val in items:
        val = float(raw_val)
        if not math.isfinite(val):
            continue
        if min_score is not None and val <= float(min_score):
            continue
        clean_items.append((str(code), val))

    if not clean_items:
        return []

    # Deterministic descending sort by score, tie-broken alphabetically by code.
    clean_items.sort(key=lambda kv: (-kv[1], kv[0]))
    ranked_codes = [c for c, _ in clean_items]

    prev_set = set(str(c) for c in prev_holdings)
    # Preserve rank ordering among retained holdings.
    selected: list[str] = [c for c in ranked_codes[:eff_buffer] if c in prev_set][:top_k]

    for code in ranked_codes:
        if len(selected) >= top_k:
            break
        if code not in selected:
            selected.append(code)
    return selected


def apply_vol_target_bond_overlay(
    target_weights: Mapping[str, float],
    realized_ann_vol: float | None,
    *,
    target_vol: float = 0.10,
    vol_floor: float = 0.05,
    max_scale: float = 1.0,
    defensive_code: str | None = "511010.SH",
    max_single_weight: float = 1.0,
) -> tuple[dict[str, float], float]:
    """Scale risky target weights by ``target_vol / max(realized_ann_vol, vol_floor)``.

    Unallocated weight from de-risking is parked into ``defensive_code`` up to
    ``max_single_weight``. Any residual beyond ``max_single_weight`` remains in
    cash. Returns ``(adjusted_weights, scale_factor)``.
    """
    clean = {
        str(k): float(v)
        for k, v in target_weights.items()
        if math.isfinite(float(v)) and float(v) > 1e-12
    }
    if not clean:
        return {}, 1.0

    orig_total = min(1.0, sum(clean.values()))
    eff_max_scale = max(0.0, float(max_scale))
    if (
        realized_ann_vol is None
        or not math.isfinite(float(realized_ann_vol))
        or float(realized_ann_vol) <= 0.0
    ):
        scale = min(1.0, eff_max_scale)
    else:
        eff_vol = max(float(realized_ann_vol), max(1e-4, float(vol_floor)))
        scale = min(eff_max_scale, max(0.0, float(target_vol) / eff_vol))

    scaled: dict[str, float] = {}
    for code, w in clean.items():
        if defensive_code and code == defensive_code:
            scaled[code] = min(w, float(max_single_weight))
        else:
            scaled[code] = min(w * scale, float(max_single_weight))

    applied_scale = float(scale)
    total_after = sum(scaled.values())
    if total_after > 1.0 + 1e-12:
        renorm = 1.0 / total_after
        for code in list(scaled):
            scaled[code] = scaled[code] * renorm
        applied_scale = applied_scale * renorm
        total_after = 1.0

    idle = max(0.0, orig_total - total_after)
    if idle > 1e-12 and defensive_code:
        existing_def = scaled.get(defensive_code, 0.0)
        room = max(0.0, float(max_single_weight) - existing_def)
        add_def = min(idle, room)
        if add_def > 1e-12:
            scaled[defensive_code] = existing_def + add_def

    return {k: v for k, v in scaled.items() if v > 1e-12}, float(applied_scale)


def _single_linkage_order(dist: np.ndarray) -> list[int]:
    """Pure-NumPy single-linkage hierarchical clustering leaf order (quasi-diagonalization)."""
    n = dist.shape[0]
    if n <= 1:
        return list(range(n))

    clusters: list[list[int]] = [[i] for i in range(n)]
    # Maintain pairwise cluster distance matrix (minimum distance for single linkage).
    dmat = dist.astype(float).copy()
    np.fill_diagonal(dmat, np.inf)

    while len(clusters) > 1:
        # Find closest pair deterministically.
        flat_idx = int(np.argmin(dmat))
        m = len(clusters)
        i, j = divmod(flat_idx, m)
        if i > j:
            i, j = j, i
        merged = clusters[i] + clusters[j]
        # Compute single-linkage distances from merged cluster to all remaining clusters.
        new_dists = np.minimum(dmat[i, :], dmat[j, :])
        # Update cluster i in place and drop cluster j.
        clusters[i] = merged
        dmat[i, :] = new_dists
        dmat[:, i] = new_dists
        dmat[i, i] = np.inf
        clusters.pop(j)
        dmat = np.delete(np.delete(dmat, j, axis=0), j, axis=1)

    return clusters[0]


def compute_hrp_weights(cov_df: pd.DataFrame) -> pd.Series:
    """Compute Marcos Lopez de Prado Hierarchical Risk Parity (HRP) weights.

    Pure-NumPy implementation requiring no external SciPy dependency.
    """
    if cov_df.empty:
        return pd.Series(dtype=float)
    n = cov_df.shape[0]
    raw_cov = np.asarray(cov_df.values, dtype=float)
    raw_diag = np.diag(raw_cov)
    healthy_mask = np.isfinite(raw_diag) & (raw_diag > 0.0)
    if not healthy_mask.any():
        return pd.Series(1.0 / n, index=cov_df.index, dtype=float)
    if not healthy_mask.all():
        healthy_pos = np.flatnonzero(healthy_mask)
        sub_w = compute_hrp_weights(cov_df.iloc[healthy_pos, healthy_pos])
        out = pd.Series(0.0, index=cov_df.index, dtype=float)
        out.iloc[healthy_pos] = sub_w.to_numpy(dtype=float)
        return out
    if n == 1:
        return pd.Series([1.0], index=cov_df.index, dtype=float)

    cov = np.nan_to_num(raw_cov, nan=0.0, posinf=0.0, neginf=0.0)
    cov = 0.5 * (cov + cov.T)
    diag = np.clip(np.diag(cov), 1e-10, None)
    std = np.sqrt(diag)
    corr = cov / np.outer(std, std)
    corr = np.clip(corr, -1.0, 1.0)
    np.fill_diagonal(corr, 1.0)
    dist = np.sqrt(np.clip(0.5 * (1.0 - corr), 0.0, 1.0))
    np.fill_diagonal(dist, 0.0)

    order = _single_linkage_order(dist)
    sorted_cols = [cov_df.index[idx] for idx in order]
    cov_clean_df = pd.DataFrame(cov, index=cov_df.index, columns=cov_df.columns)

    def _cluster_var(items: list[object]) -> float:
        sub = cov_clean_df.loc[items, items].to_numpy(dtype=float)
        ivp = 1.0 / np.clip(np.diag(sub), 1e-10, None)
        ivp /= ivp.sum()
        return max(float(ivp @ sub @ ivp), 1e-12)

    weights = pd.Series(1.0, index=sorted_cols, dtype=float)
    cluster_queue: list[list[object]] = [sorted_cols]
    while cluster_queue:
        next_queue: list[list[object]] = []
        for cl in cluster_queue:
            if len(cl) <= 1:
                continue
            mid = len(cl) // 2
            left, right = cl[:mid], cl[mid:]
            v_left = _cluster_var(left)
            v_right = _cluster_var(right)
            denom = v_left + v_right
            alpha = 1.0 - v_left / denom if denom > 0.0 else 0.5
            weights.loc[left] *= alpha
            weights.loc[right] *= 1.0 - alpha
            if len(left) > 1:
                next_queue.append(left)
            if len(right) > 1:
                next_queue.append(right)
        cluster_queue = next_queue

    out = weights.reindex(cov_df.index).fillna(0.0)
    total = float(out.sum())
    if total > 0.0:
        out = out / total
    return out


def _inv_vol_weights(frame: pd.DataFrame) -> pd.Series:
    cols = list(frame.columns)
    vols = frame.std(ddof=1)
    healthy = vols.notna() & np.isfinite(vols) & (vols > 1e-12)
    if not healthy.any():
        return pd.Series(1.0 / len(cols), index=cols, dtype=float)
    iv = 1.0 / vols.loc[healthy]
    iv_sum = float(iv.sum())
    if not math.isfinite(iv_sum) or iv_sum <= 0.0:
        return pd.Series(1.0 / len(cols), index=cols, dtype=float)
    w = pd.Series(0.0, index=cols, dtype=float)
    w.loc[healthy] = iv / iv_sum
    return w


def compute_meta_strategy_weights(
    strategy_returns: pd.DataFrame,
    *,
    method: str = "hrp",
    lookback: int = 60,
    min_weight: float = 0.0,
    max_weight: float = 1.0,
) -> pd.Series:
    """Compute strategy-of-strategies allocation weights from trailing returns.

    Supported methods: ``"hrp"``, ``"inv_vol"``, and ``"equal"``.
    """
    if strategy_returns.empty or strategy_returns.shape[1] == 0:
        return pd.Series(dtype=float)

    tail = (
        strategy_returns.tail(max(2, int(lookback)))
        .replace([np.inf, -np.inf], np.nan)
        .dropna(axis=1, how="all")
    )
    cols = list(tail.columns)
    if not cols:
        return pd.Series(dtype=float)
    if len(cols) == 1 or len(tail) < 5 or method == "equal":
        w = pd.Series(1.0 / len(cols), index=cols, dtype=float)
    elif method == "inv_vol":
        w = _inv_vol_weights(tail)
    elif method == "hrp":
        clean_tail = tail.dropna(how="any")
        if len(clean_tail) < 5:
            w = _inv_vol_weights(tail)
        else:
            cov = clean_tail.cov() * float(ASHARE_TRADING_DAYS_PER_YEAR)
            w = compute_hrp_weights(cov)
    else:
        raise ValueError(f"Unsupported meta-allocation method: {method!r}")

    lo = float(min_weight)
    hi = float(max_weight)
    if lo > 0.0 or hi < 1.0:
        # Iterative bounded projection onto {sum(w) = 1, lo <= w_i <= hi}
        vals = w.to_numpy(dtype=float).copy()
        n = len(vals)
        if lo * n <= 1.0 + 1e-12 and hi * n >= 1.0 - 1e-12:
            for _ in range(32):
                vals = np.clip(vals, lo, hi)
                diff = 1.0 - float(vals.sum())
                if abs(diff) <= 1e-12:
                    break
                free = (vals < hi - 1e-12) if diff > 0 else (vals > lo + 1e-12)
                if not free.any():
                    break
                vals[free] += diff / float(free.sum())
            w = pd.Series(vals, index=w.index, dtype=float)
        else:
            w = w.clip(lower=lo, upper=hi)
            total = float(w.sum())
            if total > 1.0 + 1e-12:
                w = w / total
    return w.reindex(strategy_returns.columns).fillna(0.0)


def compute_absorption_ratio_zscore(
    returns_df: pd.DataFrame,
    *,
    corr_window: int = 40,
    fast_window: int = 10,
    slow_window: int = 120,
    n_eigs: int = 2,
    min_assets: int = 4,
) -> float | None:
    """Compute Kritzman et al. (JPM 2011) Eigenvalue Absorption Ratio Z-score.

    Measures systemic market coupling by tracking the fraction of cross-asset
    correlation variance absorbed by the top ``n_eigs`` eigenvalues, standardized
    as ``(mean_fast - mean_slow) / std_slow``. Pure-NumPy, strictly causal.
    """
    if returns_df.empty or returns_df.shape[1] < min_assets:
        return None
    need_rows = corr_window + slow_window
    if len(returns_df) < need_rows:
        return None

    tail = returns_df.tail(need_rows + 5).replace([np.inf, -np.inf], np.nan)
    min_valid_obs = max(10, int(corr_window * 0.7))
    ar_series: list[float] = []
    for i in range(corr_window - 1, len(tail)):
        sub = (
            tail.iloc[i - corr_window + 1 : i + 1].dropna(axis=1, thresh=min_valid_obs).fillna(0.0)
        )
        if sub.shape[1] < min_assets:
            ar_series.append(float("nan"))
            continue
        vals = sub.to_numpy(dtype=float)
        stds = np.std(vals, axis=0)
        keep = stds > 1e-10
        if int(np.sum(keep)) < min_assets:
            ar_series.append(float("nan"))
            continue
        corr = np.corrcoef(vals[:, keep], rowvar=False)
        corr = np.nan_to_num(corr, nan=0.0)
        np.fill_diagonal(corr, 1.0)
        eigs = np.sort(np.linalg.eigvalsh(corr))[::-1]
        total = float(np.sum(np.clip(eigs, 0.0, None)))
        if total <= 1e-9:
            ar_series.append(float("nan"))
            continue
        k = min(max(1, int(n_eigs)), len(eigs))
        ar_series.append(float(np.sum(np.clip(eigs[:k], 0.0, None)) / total))

    s = pd.Series(ar_series, dtype=float).dropna()
    if len(s) < slow_window:
        return None
    fast_mean = float(s.tail(max(1, int(fast_window))).mean())
    slow_slice = s.tail(int(slow_window))
    slow_mean = float(slow_slice.mean())
    slow_std = max(0.01, float(slow_slice.std(ddof=1)))
    z = (fast_mean - slow_mean) / slow_std
    return float(z) if math.isfinite(z) else None


def compute_offensive_sleeve_crash_vol_scale(
    offensive_returns: pd.Series,
    *,
    target_vol: float = 0.09,
    vol_lookback: int = 30,
    ma_lookback: int = 30,
    short_return_lookback: int = 10,
    min_scale: float = 0.20,
    min_history: int = 15,
) -> float:
    """Compute strictly PIT asymmetric crash-only vol-cap scale for the offensive sleeve.

    Applies annualized realized volatility capping (``target_vol / realized_vol``,
    floored at ``min_scale``) ONLY when the offensive sleeve equity curve is in
    a negative-trend stress regime (below its trailing ``ma_lookback`` mean OR
    trailing ``short_return_lookback`` cumulative return < 0). Upside high-vol
    surges remain unscaled (returns ``1.0``).
    """
    clean = pd.to_numeric(offensive_returns, errors="coerce").replace([np.inf, -np.inf], np.nan)
    if isinstance(clean.index, pd.DatetimeIndex) and not clean.index.is_monotonic_increasing:
        clean = clean.sort_index(kind="mergesort")
    clean = clean.dropna()
    req_min = max(2, int(min_history))
    if len(clean) < req_min:
        return 1.0

    vlb = max(2, int(vol_lookback))
    mlb = max(2, int(ma_lookback))
    slb = max(1, int(short_return_lookback))
    tail_len = max(vlb, mlb, slb + 1)
    tail = clean.tail(tail_len)

    eq = (1.0 + tail).cumprod()
    cur_eq = float(eq.iloc[-1])
    ma_val = float(eq.tail(min(len(eq), mlb)).mean())
    below_ma = math.isfinite(cur_eq) and math.isfinite(ma_val) and cur_eq < ma_val

    neg_short = False
    if len(eq) > slb:
        prev_eq = float(eq.iloc[-(slb + 1)])
        if math.isfinite(prev_eq) and prev_eq > 0.0 and math.isfinite(cur_eq):
            neg_short = (cur_eq / prev_eq - 1.0) < 0.0

    if not (below_ma or neg_short):
        return 1.0

    vol_slice = tail.tail(min(len(tail), vlb))
    if len(vol_slice) < 2:
        return 1.0
    ann_vol = float(vol_slice.std(ddof=1) * math.sqrt(float(ASHARE_TRADING_DAYS_PER_YEAR)))
    if not math.isfinite(ann_vol) or ann_vol <= 1e-12:
        return 1.0

    tv = float(target_vol)
    ms = float(min_scale)
    if not math.isfinite(tv) or tv <= 0.0 or not math.isfinite(ms):
        return 1.0
    lo = float(np.clip(ms, 0.0, 1.0))
    return float(np.clip(tv / ann_vol, lo, 1.0))
