"""Gate 1: ETF card/profile contract, warmup-safe 5-cutoff PIT causality, and 0-seed determinism."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd

from ..cards import load_card
from ..core.time import SHANGHAI_TZ, normalize_shanghai_utc
from ..data.views import StrategyDataView
from ..intent.models import IntentBuildResult
from ..models import DecisionContext
from ..profiles import load_profile
from ..registry import RegisteredStrategy
from ..runtime_spec import build_runtime_spec
from ..strategy_api import StrategyRequest
from .hashing import (
    CASH_SENTINEL_SYMBOL,
    REQUIRED_WEIGHT_COLUMNS,
    compute_weights_sha256,
    normalize_weights_frame,
)

_SHANGHAI_TZ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Gate1Result:
    passed: bool
    reasons: tuple[str, ...]
    soft_warnings: tuple[str, ...]
    causality_5cutoff_pass: bool
    determinism_0seed_pass: bool
    cutoffs_checked: tuple[str, ...]


def _is_fixture_profile(profile_id: str) -> bool:
    low = profile_id.strip().lower()
    return low == "fixture" or low.startswith("fixture_") or low.endswith("_fixture")


def _normalize_dates_shanghai_naive(series: pd.Series) -> pd.Series:
    utc = normalize_shanghai_utc(series, errors="coerce")
    return utc.dt.tz_convert(SHANGHAI_TZ).dt.tz_localize(None).dt.normalize()


def _slice_dataset_as_of(
    df: pd.DataFrame,
    as_of: pd.Timestamp,
    known_cutoff: pd.Timestamp,
) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    mask = pd.Series(True, index=df.index)
    if "trade_date" in df.columns:
        mask &= _normalize_dates_shanghai_naive(df["trade_date"]) <= as_of
    if "ex_date" in df.columns:
        mask &= _normalize_dates_shanghai_naive(df["ex_date"]) <= as_of
    if "known_at" in df.columns:
        known_utc = normalize_shanghai_utc(df["known_at"], errors="coerce")
        cutoff_utc = (
            known_cutoff.tz_convert("UTC")
            if known_cutoff.tzinfo
            else known_cutoff.tz_localize(SHANGHAI_TZ).tz_convert("UTC")
        )
        mask &= known_utc.notna() & (known_utc <= cutoff_utc)
    return df.loc[mask].copy()


def replay_strategy_weights(
    registered: RegisteredStrategy,
    *,
    profile_id: str,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    start_date: str | None = None,
    end_date: str | None = None,
    extra_datasets: Mapping[str, pd.DataFrame] | None = None,
    data_snapshot_id: str = "admission_snapshot",
    run_id: str = "admit_check",
    carry_forward: bool = True,
    skip_non_rebalance_days: bool = False,
) -> pd.DataFrame:
    """Replay an ETF strategy causally across trading dates, returning canonical target weights."""
    card = load_card(registered.card_path)
    profile_path = registered.profile_path(profile_id)
    if profile_path is None or not profile_path.is_file():
        raise FileNotFoundError(
            f"profile {profile_id!r} not found for strategy {registered.strategy_id}"
        )
    profile = load_profile(
        profile_path,
        strategy_id=registered.strategy_id,
        strategy_version=registered.version,
        profile_id=profile_id,
    )
    runtime = build_runtime_spec(
        card,
        allocation=1.0,
        profile_id=profile_id,
        mode="backtest",
        profile=profile,
        strategy_entrypoint=registered.strategy_entrypoint,
    )

    px = prices.copy()
    if px.empty or "trade_date" not in px.columns:
        return pd.DataFrame(columns=list(REQUIRED_WEIGHT_COLUMNS))
    px["trade_date"] = _normalize_dates_shanghai_naive(px["trade_date"])
    px = px.dropna(subset=["trade_date"]).sort_values("trade_date", kind="mergesort")
    px = px.reset_index(drop=True)
    px_date_ns = px["trade_date"].to_numpy(dtype="datetime64[ns]").view("int64")
    all_dates = sorted(pd.Timestamp(d) for d in px["trade_date"].dropna().unique())
    if start_date is not None:
        s_ts = _normalize_dates_shanghai_naive(pd.Series([start_date])).iloc[0]
        all_dates = [d for d in all_dates if d >= s_ts]
    if end_date is not None:
        e_ts = _normalize_dates_shanghai_naive(pd.Series([end_date])).iloc[0]
        all_dates = [d for d in all_dates if d <= e_ts]
    if not all_dates:
        return pd.DataFrame(columns=list(REQUIRED_WEIGHT_COLUMNS))

    extra_norm: dict[str, pd.DataFrame] = {}
    if extra_datasets:
        for name, frame in extra_datasets.items():
            copied = frame.copy()
            if "trade_date" in copied.columns and not copied.empty:
                copied["trade_date"] = _normalize_dates_shanghai_naive(copied["trade_date"])
            if "ex_date" in copied.columns and not copied.empty:
                copied["ex_date"] = _normalize_dates_shanghai_naive(copied["ex_date"])
            extra_norm[str(name)] = copied

    rows: list[dict[str, Any]] = []
    last_weights: list[tuple[str, float, float]] = []
    data_blocked_dates: list[str] = []

    rebal_date_set: set[pd.Timestamp] | None = None
    if skip_non_rebalance_days and all_dates:
        reb_obj = getattr(runtime, "rebalance", None) or profile.raw.get("rebalance")
        reb_freq = (
            str(
                reb_obj.get("frequency") or reb_obj.get("cadence") or reb_obj.get("type") or ""
            ).lower()
            if isinstance(reb_obj, Mapping)
            else str(getattr(reb_obj, "frequency", "") or "").lower()
        )
        s_all = pd.Series(all_dates)
        if reb_freq == "monthly":
            rebal_date_set = set(
                s_all[s_all.dt.to_period("M") != s_all.dt.to_period("M").shift(-1)]
            )
        elif reb_freq in ("weekly", "biweekly"):
            wk_ends = list(s_all[s_all.dt.to_period("W") != s_all.dt.to_period("W").shift(-1)])
            rebal_date_set = set(wk_ends[::2] if reb_freq == "biweekly" else wk_ends)

    for as_of in all_dates:
        if rebal_date_set is not None and as_of not in rebal_date_set:
            if carry_forward and last_weights:
                date_str = as_of.strftime("%Y-%m-%d")
                for sym, wt, cw in last_weights:
                    rows.append(
                        {
                            "date": date_str,
                            "symbol": sym,
                            "target_weight": wt,
                            "cash_target_weight": cw,
                        }
                    )
            continue
        as_of_d = as_of.date()
        known_cutoff = datetime.combine(as_of_d, time(15, 0), tzinfo=_SHANGHAI_TZ)
        known_cutoff_ts = pd.Timestamp(known_cutoff)
        decision_at = datetime.combine(as_of_d, time(15, 5), tzinfo=_SHANGHAI_TZ)
        effective_from = datetime.combine(
            as_of_d + timedelta(days=1), time(9, 30), tzinfo=_SHANGHAI_TZ
        )

        end_idx = int(np.searchsorted(px_date_ns, as_of.value, side="right"))
        px_slice = px.iloc[:end_idx]
        datasets: dict[str, pd.DataFrame] = {
            "etf_market_daily": px_slice,
            "etf_instrument_master": instruments.copy(),
        }
        for name, frame in extra_norm.items():
            datasets[name] = _slice_dataset_as_of(frame, as_of, known_cutoff_ts)

        view = StrategyDataView(
            _price_frame=px_slice,
            _instrument_frame=instruments.copy(),
            as_of=as_of,
            known_cutoff=known_cutoff_ts,
            _dataset_frames=datasets,
        )
        ctx = DecisionContext(
            run_id=run_id,
            as_of_date=as_of_d,
            known_cutoff=known_cutoff,
            decision_at=decision_at,
            effective_from=effective_from,
            mode="backtest",
            data_snapshot_id=data_snapshot_id,
        )
        req = StrategyRequest(runtime=runtime, context=ctx, data=view)
        res_obj = registered.strategy(req)
        if not isinstance(res_obj, IntentBuildResult):
            raise TypeError(
                f"strategy {registered.strategy_id} returned {type(res_obj)!r}, "
                "expected IntentBuildResult"
            )
        if res_obj.status == "READY" and res_obj.snapshot is not None:
            cash_w = float(res_obj.snapshot.cash_target_weight)
            day_items: list[tuple[str, float, float]] = []
            if not res_obj.intents.empty:
                has_mult = "exposure_multiplier" in res_obj.intents.columns
                for idx in range(len(res_obj.intents)):
                    row_s = res_obj.intents.iloc[idx]
                    code = str(row_s["security_code"])
                    mult = float(row_s["exposure_multiplier"]) if has_mult else 1.0
                    if not np.isfinite(mult):
                        mult = 1.0
                    wt = float(row_s["target_weight"]) * mult
                    day_items.append((code, wt, cash_w))
            if not day_items:
                # Preserve explicit full-cash liquidation so replay zeroes prior risky holdings.
                day_items = [(CASH_SENTINEL_SYMBOL, 0.0, cash_w)]
            last_weights = day_items
        elif res_obj.status == "NO_REBALANCE" and carry_forward:
            day_items = list(last_weights)
        elif res_obj.status == "DATA_BLOCKED":
            data_blocked_dates.append(as_of.strftime("%Y-%m-%d"))
            day_items = [(CASH_SENTINEL_SYMBOL, 0.0, 1.0)]
            last_weights = []
        else:
            day_items = []
            last_weights = []

        date_str = as_of.strftime("%Y-%m-%d")
        for sym, wt, cw in day_items:
            rows.append(
                {
                    "date": date_str,
                    "symbol": sym,
                    "target_weight": wt,
                    "cash_target_weight": cw,
                }
            )

    if not rows:
        empty = pd.DataFrame(columns=list(REQUIRED_WEIGHT_COLUMNS))
        if data_blocked_dates:
            empty.attrs["data_blocked_dates"] = data_blocked_dates
        return empty
    out = normalize_weights_frame(pd.DataFrame(rows))
    if data_blocked_dates:
        out.attrs["data_blocked_dates"] = data_blocked_dates
    return out


def validate_etf_weights_frame(weights_df: pd.DataFrame) -> list[str]:
    """Validate non-empty, finite, long-only, gross-capped ETF target weights."""
    errs: list[str] = []
    if weights_df.empty:
        return ["target weights frame is empty"]
    try:
        norm = normalize_weights_frame(weights_df)
    except ValueError as exc:
        return [str(exc)]
    if norm["target_weight"].isna().any() or not np.isfinite(norm["target_weight"]).all():
        errs.append("target_weight contains NaN or non-finite values")
    if norm["cash_target_weight"].isna().any() or not np.isfinite(norm["cash_target_weight"]).all():
        errs.append("cash_target_weight contains NaN or non-finite values")
    if (norm["target_weight"] < -1e-12).any():
        errs.append("long-only ETF target_weight contains negative values")
    if (norm["cash_target_weight"] < -1e-12).any():
        errs.append("cash_target_weight contains negative values")
    if (norm["cash_target_weight"] > 1.0 + 1e-6).any():
        errs.append("cash_target_weight exceeds 1.0")
    cash_rows = norm.loc[norm["symbol"] == CASH_SENTINEL_SYMBOL, "target_weight"]
    if not cash_rows.empty and (cash_rows.abs() > 1e-12).any():
        errs.append("cash sentinel row must have target_weight == 0.0")
    if norm.duplicated(subset=["date", "symbol"]).any():
        errs.append("target weights contain duplicate (date, symbol) rows")
    if not errs:
        daily_risk = norm.groupby("date")["target_weight"].sum()
        daily_cash = norm.groupby("date")["cash_target_weight"].max()
        if (daily_risk > 1.0 + 1e-6).any():
            errs.append(
                f"daily gross target_weight exceeds 1.0 (max={float(daily_risk.max()):.4f})"
            )
        if ((daily_risk + daily_cash) > 1.0 + 1e-6).any():
            errs.append(
                "daily target_weight + cash_target_weight exceeds 1.0 "
                f"(max={float((daily_risk + daily_cash).max()):.4f})"
            )
    return errs


def run_gate1(
    *,
    registered: RegisteredStrategy,
    profile_id: str,
    full_weights: pd.DataFrame,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    start_date: str | None = None,
    end_date: str | None = None,
    extra_datasets: Mapping[str, pd.DataFrame] | None = None,
    n_cutoffs: int = 5,
) -> Gate1Result:
    """Run Gate 1: card/profile validation, weights sanity, determinism, 5-cutoff causality."""
    reasons: list[str] = []
    warnings: list[str] = []

    try:
        load_card(registered.card_path)
    except Exception as exc:
        reasons.append(f"CARD_INVALID: {exc}")

    if registered.strategy_id.endswith("_fixture"):
        reasons.append(f"FIXTURE_STRATEGY_FORBIDDEN: {registered.strategy_id!r} cannot be admitted")
    if _is_fixture_profile(profile_id):
        reasons.append(f"FIXTURE_PROFILE_FORBIDDEN: {profile_id!r} cannot be admitted")

    profile_path = registered.profile_path(profile_id)
    if profile_path is None or not profile_path.is_file():
        reasons.append(f"PROFILE_MISSING: {profile_id!r}")
    else:
        try:
            load_profile(
                profile_path,
                strategy_id=registered.strategy_id,
                strategy_version=registered.version,
                profile_id=profile_id,
            )
        except Exception as exc:
            reasons.append(f"PROFILE_INVALID: {exc}")

    blocked_dates = full_weights.attrs.get("data_blocked_dates")
    if blocked_dates:
        reasons.append(f"DATA_BLOCKED_IN_REPLAY: {len(blocked_dates)} blocked date(s)")

    reasons.extend(validate_etf_weights_frame(full_weights))

    if reasons:
        return Gate1Result(
            passed=False,
            reasons=tuple(reasons),
            soft_warnings=tuple(warnings),
            causality_5cutoff_pass=False,
            determinism_0seed_pass=False,
            cutoffs_checked=(),
        )

    # 0-seed determinism check (replay full window a second time and verify bit-identical SHA-256)
    full_sha = compute_weights_sha256(full_weights)
    second_weights = replay_strategy_weights(
        registered,
        profile_id=profile_id,
        prices=prices,
        instruments=instruments,
        start_date=start_date,
        end_date=end_date,
        extra_datasets=extra_datasets,
    )
    det_pass = compute_weights_sha256(second_weights) == full_sha
    if not det_pass:
        reasons.append(
            "NONDETERMINISTIC_STRATEGY: repeated replay produced different weights SHA256"
        )

    # 5-cutoff PIT truncation causality check strictly after first active signal date
    norm_full = normalize_weights_frame(full_weights)
    active_dates = sorted(norm_full["date"].unique())
    causality_pass = True
    cutoffs_checked: list[str] = []
    if len(active_dates) >= 10:
        idx = np.linspace(
            max(1, int(len(active_dates) * 0.20)),
            int(len(active_dates) * 0.85),
            max(1, int(n_cutoffs)),
            dtype=int,
        )
        cutoffs = sorted({active_dates[i] for i in idx})
        px = prices.copy()
        px["trade_date"] = _normalize_dates_shanghai_naive(px["trade_date"])

        for cutoff_str in cutoffs:
            cutoffs_checked.append(cutoff_str)
            cutoff_ts = pd.Timestamp(cutoff_str)
            cutoff_known_ts = pd.Timestamp(
                datetime.combine(cutoff_ts.date(), time(15, 0), tzinfo=_SHANGHAI_TZ)
            )
            trunc_px = px.loc[px["trade_date"] <= cutoff_ts].copy()
            trunc_extra = (
                {
                    k: _slice_dataset_as_of(v, cutoff_ts, cutoff_known_ts)
                    for k, v in extra_datasets.items()
                }
                if extra_datasets
                else None
            )
            trunc_w = replay_strategy_weights(
                registered,
                profile_id=profile_id,
                prices=trunc_px,
                instruments=instruments,
                start_date=start_date,
                end_date=cutoff_str,
                extra_datasets=trunc_extra,
            )
            lhs = norm_full.loc[norm_full["date"] <= cutoff_str].reset_index(drop=True)
            rhs = normalize_weights_frame(trunc_w)
            rhs = rhs.loc[rhs["date"] <= cutoff_str].reset_index(drop=True)
            if compute_weights_sha256(lhs) != compute_weights_sha256(rhs):
                causality_pass = False
                reasons.append(
                    f"LOOKAHEAD_LEAKAGE: weights <= {cutoff_str} changed under PIT truncation"
                )
                break
    else:
        causality_pass = False
        reasons.append(
            f"SHORT_ACTIVE_HISTORY_5CUTOFF_FAILED: only {len(active_dates)} active dates (< 10)"
        )

    return Gate1Result(
        passed=len(reasons) == 0,
        reasons=tuple(reasons),
        soft_warnings=tuple(warnings),
        causality_5cutoff_pass=causality_pass,
        determinism_0seed_pass=det_pass,
        cutoffs_checked=tuple(cutoffs_checked),
    )
