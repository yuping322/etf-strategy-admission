"""Reusable portfolio construction, risk-overlay, and meta-allocation components.

All functions in this module are strictly stateless and point-in-time safe:
they operate only on inputs already known at the decision timestamp.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd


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
    buffer_set = set(ranked_codes[:eff_buffer])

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
    clean = {str(k): float(v) for k, v in target_weights.items() if math.isfinite(float(v)) and float(v) > 1e-12}
    if not clean:
        return {}, 1.0

    if realized_ann_vol is None or not math.isfinite(float(realized_ann_vol)) or float(realized_ann_vol) <= 0.0:
        scale = 1.0
    else:
        eff_vol = max(float(realized_ann_vol), max(1e-4, float(vol_floor)))
        scale = min(float(max_scale), max(0.0, float(target_vol) / eff_vol))

    scaled: dict[str, float] = {}
    for code, w in clean.items():
        if defensive_code and code == defensive_code:
            scaled[code] = min(w, float(max_single_weight))
        else:
            scaled[code] = min(w * scale, float(max_single_weight))

    total_after = sum(scaled.values())
    if total_after > 1.0 + 1e-12:
        for code in list(scaled):
            scaled[code] = scaled[code] / total_after
        total_after = 1.0

    idle = max(0.0, 1.0 - total_after)
    if idle > 1e-12 and defensive_code:
        existing_def = scaled.get(defensive_code, 0.0)
        room = max(0.0, float(max_single_weight) - existing_def)
        add_def = min(idle, room)
        if add_def > 1e-12:
            scaled[defensive_code] = existing_def + add_def

    return {k: v for k, v in scaled.items() if v > 1e-12}, float(scale)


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
    if n == 1:
        return pd.Series([1.0], index=cov_df.index, dtype=float)

    cov = np.nan_to_num(np.asarray(cov_df.values, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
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
            alpha = 1.0 - v_left / (v_left + v_right + 1e-12)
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

    tail = strategy_returns.tail(max(2, int(lookback))).dropna(axis=1, how="all")
    cols = list(tail.columns)
    if not cols:
        return pd.Series(dtype=float)
    if len(cols) == 1 or len(tail) < 5 or method == "equal":
        w = pd.Series(1.0 / len(cols), index=cols, dtype=float)
    elif method == "inv_vol":
        vols = tail.std(ddof=1).fillna(1.0).clip(lower=1e-6)
        iv = 1.0 / vols
        w = iv / iv.sum()
    elif method == "hrp":
        clean_tail = tail.dropna(how="any")
        if len(clean_tail) < 5:
            vols = tail.std(ddof=1).fillna(1.0).clip(lower=1e-6)
            iv = 1.0 / vols
            w = iv / iv.sum()
        else:
            cov = clean_tail.cov() * 243.0
            w = compute_hrp_weights(cov)
    else:
        raise ValueError(f"Unsupported meta-allocation method: {method!r}")

    lo = float(min_weight)
    hi = float(max_weight)
    if lo > 0.0 or hi < 1.0:
        # Iterative bounded projection onto {sum(w) = 1, lo <= w_i <= hi}
        vals = w.to_numpy(dtype=float).copy()
        n = len(vals)
        if lo * n <= 1.0 <= hi * n:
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
            if total > 0.0:
                w = w / total
    return w.reindex(strategy_returns.columns).fillna(0.0)
