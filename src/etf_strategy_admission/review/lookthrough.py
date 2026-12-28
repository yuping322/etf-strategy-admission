"""Gate G2: Full-history look-through exposure matrix and overlap diagnostics."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .portfolio import _normalize_trade_date

CANONICAL_MACRO_BUCKETS: tuple[str, ...] = (
    "CN_LONG_BOND",
    "CN_CASH_SHORT_BOND",
    "GOLD",
    "CN_EQUITY_BROAD",
    "CN_EQUITY_SMALL",
    "CN_EQUITY_SECTOR",
    "US_CROSS_BORDER",
    "EX_US_CROSS_BORDER",
    "COMMODITY_NON_GOLD",
    "OTHER",
)


@dataclass(frozen=True)
class LookthroughConfig:
    """Thresholds and bucket settings for Gate G2 look-through overlap evaluation."""

    time_avg_overlap_promote: float = 0.50
    time_avg_overlap_reject: float = 0.65
    stress_overlap_promote: float = 0.55
    stress_overlap_reject: float = 0.70
    crowded_tailwind_buckets: tuple[str, ...] = ("CN_LONG_BOND", "GOLD", "US_CROSS_BORDER")
    crowded_bucket_max_avg_weight: float = 0.65
    core_stress_drawdown_threshold: float = -0.02


def _empty_wide_frame() -> pd.DataFrame:
    return pd.DataFrame(index=pd.DatetimeIndex([], name="trade_date"))


def _normalize_date_index(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return _empty_wide_frame()
    normalized = frame.copy()
    idx_series = pd.Series(normalized.index, index=normalized.index)
    norm_idx = _normalize_trade_date(idx_series)
    valid = norm_idx.notna()
    if not valid.any():
        return _empty_wide_frame()
    normalized = normalized.loc[valid.to_numpy()].copy()
    normalized.index = pd.DatetimeIndex(norm_idx.loc[valid].to_numpy(), name="trade_date")
    if normalized.index.has_duplicates:
        normalized = normalized.groupby(level=0).sum()
    return normalized.sort_index()


def _normalize_calendar_dates(calendar_dates: pd.DatetimeIndex | None) -> pd.DatetimeIndex | None:
    if calendar_dates is None or len(calendar_dates) == 0:
        return None
    norm = _normalize_trade_date(pd.Series(calendar_dates)).dropna().unique()
    if len(norm) == 0:
        return None
    return pd.DatetimeIndex(sorted(norm), name="trade_date")


def map_weights_to_buckets(
    holdings: pd.DataFrame,
    bucket_map: dict[str, str],
    *,
    weight_col: str = "actual_weight",
    key_col: str = "security_code",
    calendar_dates: pd.DatetimeIndex | None = None,
    fallback_to_key: bool = False,
) -> pd.DataFrame:
    """Aggregate dated holdings into a wide matrix of macro bucket (or clone group) weights."""
    cal_idx = _normalize_calendar_dates(calendar_dates)
    required = {"trade_date", key_col, weight_col}
    if holdings.empty or not required.issubset(holdings.columns):
        return _empty_wide_frame()

    frame = holdings[["trade_date", key_col, weight_col]].copy()
    frame["trade_date"] = _normalize_trade_date(frame["trade_date"])
    frame = frame.dropna(subset=["trade_date"])
    if frame.empty:
        return _empty_wide_frame()

    keys = frame[key_col].astype(str).str.strip()
    mapped = keys.map(bucket_map)
    frame["_bucket"] = (mapped.fillna(keys) if fallback_to_key else mapped.fillna("OTHER")).astype(
        str
    )
    weights_num = (
        pd.to_numeric(frame[weight_col], errors="coerce")
        .replace([np.inf, -np.inf], np.nan)
        .fillna(0.0)
    )
    frame["_weight"] = weights_num.clip(lower=0.0)

    grouped = frame.groupby(["trade_date", "_bucket"], as_index=False)["_weight"].sum()
    wide = grouped.pivot(index="trade_date", columns="_bucket", values="_weight").fillna(0.0)
    wide = wide.sort_index().astype(float)
    if cal_idx is not None:
        wide = wide.reindex(cal_idx, fill_value=0.0)
    wide.index = pd.DatetimeIndex(wide.index, name="trade_date")
    wide.columns.name = None
    return wide


def _aligned_dates(
    left_wide: pd.DataFrame,
    right_wide: pd.DataFrame,
    mask_dates: pd.DatetimeIndex | None = None,
) -> pd.DatetimeIndex:
    if left_wide.empty or right_wide.empty:
        return pd.DatetimeIndex([], name="trade_date")
    common = left_wide.index.intersection(right_wide.index).sort_values()
    if mask_dates is not None:
        mask_series = _normalize_trade_date(pd.Series(mask_dates))
        norm_mask = pd.DatetimeIndex(mask_series.dropna().unique())
        common = common.intersection(norm_mask).sort_values()
    return common


def time_averaged_overlap(
    left_wide: pd.DataFrame,
    right_wide: pd.DataFrame,
    *,
    mask_dates: pd.DatetimeIndex | None = None,
) -> float:
    """Return the mean over aligned dates of ``sum_g min(w_left, w_right)``."""
    if left_wide.empty or right_wide.empty:
        return 0.0

    left_norm = _normalize_date_index(left_wide)
    right_norm = _normalize_date_index(right_wide)
    common = _aligned_dates(left_norm, right_norm, mask_dates=mask_dates)
    if common.empty:
        return 0.0

    all_cols = left_norm.columns.union(right_norm.columns)
    left_vals = left_norm.reindex(index=common, columns=all_cols, fill_value=0.0).to_numpy(
        dtype=float
    )
    right_vals = right_norm.reindex(index=common, columns=all_cols, fill_value=0.0).to_numpy(
        dtype=float
    )
    daily_overlap = np.minimum(left_vals, right_vals).sum(axis=1)
    return float(np.mean(daily_overlap))


def _stress_dates_for_core(
    core_daily_returns: pd.DataFrame | None,
    core_id: str,
    drawdown_threshold: float,
) -> pd.DatetimeIndex | None:
    """Identify dates where a core engine's cumulative drawdown is at or below threshold."""
    if core_daily_returns is None or core_daily_returns.empty:
        return None

    returns_df = core_daily_returns
    if "trade_date" in returns_df.columns:
        returns_df = returns_df.copy()
        returns_df["trade_date"] = _normalize_trade_date(returns_df["trade_date"])
        returns_df = returns_df.dropna(subset=["trade_date"]).set_index("trade_date")
    else:
        returns_df = _normalize_date_index(returns_df)

    if core_id not in returns_df.columns or returns_df.empty:
        return None

    series = pd.to_numeric(returns_df[core_id], errors="coerce").dropna().sort_index()
    if series.empty:
        return None

    nav = (1.0 + series).cumprod()
    running_peak = nav.cummax().clip(lower=1.0)
    drawdown = nav / running_peak - 1.0
    stress_idx = drawdown.index[drawdown <= drawdown_threshold]
    return pd.DatetimeIndex(stress_idx, name="trade_date")


def evaluate_g2_lookthrough(
    candidate_holdings: pd.DataFrame,
    core_holdings_by_id: dict[str, pd.DataFrame],
    core_daily_returns: pd.DataFrame | None,
    bucket_map: dict[str, str],
    clone_group_map: dict[str, str] | None = None,
    config: LookthroughConfig | None = None,
    calendar_dates: pd.DatetimeIndex | None = None,
) -> dict[str, object]:
    """Evaluate Gate G2 full-history look-through overlap and crowded-tailwind exposure."""
    cfg = config or LookthroughConfig()
    cal_idx = _normalize_calendar_dates(calendar_dates)
    effective_clone_map = clone_group_map if clone_group_map else None

    cand_bucket_wide = map_weights_to_buckets(
        candidate_holdings,
        bucket_map,
        calendar_dates=cal_idx,
    )
    cand_clone_wide = (
        map_weights_to_buckets(
            candidate_holdings,
            effective_clone_map,
            calendar_dates=cal_idx,
            fallback_to_key=True,
        )
        if effective_clone_map is not None
        else _empty_wide_frame()
    )

    extra_buckets = tuple(
        col for col in cand_bucket_wide.columns if col not in CANONICAL_MACRO_BUCKETS
    )
    bucket_avg_weights: dict[str, float] = {
        bucket: float(cand_bucket_wide[bucket].mean())
        if (not cand_bucket_wide.empty and bucket in cand_bucket_wide.columns)
        else 0.0
        for bucket in (*CANONICAL_MACRO_BUCKETS, *extra_buckets)
    }

    crowded_tailwind_avg_weight = float(
        sum(bucket_avg_weights.get(bucket, 0.0) for bucket in cfg.crowded_tailwind_buckets)
    )
    max_single_crowded_bucket_avg_weight = float(
        max(
            (bucket_avg_weights.get(bucket, 0.0) for bucket in cfg.crowded_tailwind_buckets),
            default=0.0,
        )
    )

    pairwise_overlap: dict[str, dict[str, float | int | None]] = {}
    macro_time_avgs: list[float] = []
    clone_time_avgs: list[float] = []
    macro_stresses: list[float] = []
    clone_stresses: list[float] = []
    total_aligned_dates = 0

    for core_id, core_holdings in core_holdings_by_id.items():
        core_bucket_wide = map_weights_to_buckets(
            core_holdings,
            bucket_map,
            calendar_dates=cal_idx,
        )
        aligned_count = int(len(_aligned_dates(cand_bucket_wide, core_bucket_wide)))
        total_aligned_dates += aligned_count
        macro_time_avg = time_averaged_overlap(cand_bucket_wide, core_bucket_wide)
        macro_time_avgs.append(macro_time_avg)

        clone_time_avg: float | None = None
        core_clone_wide = _empty_wide_frame()
        if effective_clone_map is not None:
            core_clone_wide = map_weights_to_buckets(
                core_holdings,
                effective_clone_map,
                calendar_dates=cal_idx,
                fallback_to_key=True,
            )
            clone_time_avg = time_averaged_overlap(cand_clone_wide, core_clone_wide)
            clone_time_avgs.append(clone_time_avg)

        stress_dates = _stress_dates_for_core(
            core_daily_returns,
            core_id,
            cfg.core_stress_drawdown_threshold,
        )
        macro_stress: float | None = None
        clone_stress: float | None = None
        stress_date_count = 0

        if stress_dates is not None and not stress_dates.empty:
            aligned_stress = _aligned_dates(
                cand_bucket_wide, core_bucket_wide, mask_dates=stress_dates
            )
            stress_date_count = int(len(aligned_stress))
            if stress_date_count > 0:
                macro_stress = time_averaged_overlap(
                    cand_bucket_wide, core_bucket_wide, mask_dates=stress_dates
                )
                macro_stresses.append(macro_stress)
                if effective_clone_map is not None:
                    clone_stress = time_averaged_overlap(
                        cand_clone_wide, core_clone_wide, mask_dates=stress_dates
                    )
                    clone_stresses.append(clone_stress)

        pairwise_overlap[core_id] = {
            "macro_bucket_time_avg_overlap": macro_time_avg,
            "clone_group_time_avg_overlap": clone_time_avg,
            "macro_bucket_stress_overlap": macro_stress,
            "clone_group_stress_overlap": clone_stress,
            "aligned_date_count": aligned_count,
            "stress_date_count": stress_date_count,
        }

    max_macro_time_avg = max(macro_time_avgs) if macro_time_avgs else 0.0
    max_clone_time_avg = max(clone_time_avgs) if clone_time_avgs else None
    max_time_avg_overlap = (
        max(max_macro_time_avg, max_clone_time_avg)
        if max_clone_time_avg is not None
        else max_macro_time_avg
    )

    max_macro_stress = max(macro_stresses) if macro_stresses else None
    max_clone_stress = max(clone_stresses) if clone_stresses else None
    stress_candidates = [v for v in (max_macro_stress, max_clone_stress) if v is not None]
    max_stress_overlap = max(stress_candidates) if stress_candidates else None

    flags: list[str] = []
    is_reject = False
    is_watch = False

    if cand_bucket_wide.empty:
        flags.append("DATA_MISSING_CANDIDATE_HOLDINGS")
        is_watch = True
    if not core_holdings_by_id:
        flags.append("DATA_MISSING_CORE_HOLDINGS")
        is_watch = True
    elif not cand_bucket_wide.empty and total_aligned_dates == 0:
        flags.append("DATA_NO_ALIGNED_CORE_DATES")
        is_watch = True

    if max_time_avg_overlap >= cfg.time_avg_overlap_reject:
        flags.append("TIME_AVG_OVERLAP_REJECT")
        is_reject = True
    elif max_time_avg_overlap >= cfg.time_avg_overlap_promote:
        flags.append("TIME_AVG_OVERLAP_WATCH")
        is_watch = True

    if max_stress_overlap is not None:
        if max_stress_overlap >= cfg.stress_overlap_reject:
            flags.append("STRESS_OVERLAP_REJECT")
            is_reject = True
        elif max_stress_overlap >= cfg.stress_overlap_promote:
            flags.append("STRESS_OVERLAP_WATCH")
            is_watch = True

    if crowded_tailwind_avg_weight > cfg.crowded_bucket_max_avg_weight:
        flags.append("CROWDED_TAILWIND_EXPOSURE")
        is_watch = True

    status = "REJECT" if is_reject else ("WATCH" if is_watch else "PASS")

    metrics: dict[str, float | int | None] = {
        "max_time_avg_overlap": max_time_avg_overlap,
        "max_macro_bucket_time_avg_overlap": max_macro_time_avg,
        "max_clone_group_time_avg_overlap": max_clone_time_avg,
        "max_stress_overlap": max_stress_overlap,
        "max_macro_bucket_stress_overlap": max_macro_stress,
        "max_clone_group_stress_overlap": max_clone_stress,
        "crowded_tailwind_avg_weight": crowded_tailwind_avg_weight,
        "max_single_crowded_bucket_avg_weight": max_single_crowded_bucket_avg_weight,
        "candidate_date_count": int(len(cand_bucket_wide)),
        "core_engine_count": int(len(core_holdings_by_id)),
    }

    return {
        "gate": "G2_LOOKTHROUGH_OVERLAP",
        "status": status,
        "flags": flags,
        "metrics": metrics,
        "pairwise_overlap": pairwise_overlap,
        "bucket_avg_weights": bucket_avg_weights,
    }
