"""Stage 2: component strategy resolution, signal evaluation, and weight aggregation."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ...accounting import TargetWeightAccount
from ...core.metrics import ASHARE_TRADING_DAYS_PER_YEAR
from ...core.parsing import normalize_trade_date
from ...data.universe import build_membership, load_universe_definition
from ...data.views import StrategyDataView
from ...intent.validation import validate_intents
from ...models import DecisionContext
from ...portfolio.aggregator import PortfolioAllocator
from ...registry import StrategyRegistry
from ...registry_capabilities import resolve_default_price_mode
from ...runner import (
    StrategyRequest,
    _evaluate_strategy,
    build_runtime_spec,
    load_card,
    load_profile,
)
from ...taxonomy import classify_card
from .execution import empty_target_df, new_target_weight_account


@dataclass
class SubStrategyState:
    """Mutable simulation state for one component strategy inside a portfolio backtest."""

    key: tuple[str, str]
    strategy_id: str
    version: str
    weight: float
    strategy_fn: Any
    runtime: Any
    universe_id: str | None
    universe_frame: pd.DataFrame | None
    price_mode: str
    account: TargetWeightAccount
    last_rebalance: pd.Timestamp | None = None
    pending_target: pd.DataFrame = field(default_factory=empty_target_df)
    pending_rebalance: bool = False
    last_weights: dict[str, float] = field(default_factory=dict)
    nav_history: list[tuple[pd.Timestamp, float]] = field(default_factory=list)


def _target_df_to_weights(frame: pd.DataFrame) -> dict[str, float]:
    if frame is None or frame.empty:
        return {}
    out: dict[str, float] = {}
    for row in frame.itertuples(index=False):
        code = str(getattr(row, "security_code"))
        raw_w = float(getattr(row, "target_weight"))
        raw_m = float(getattr(row, "exposure_multiplier", 1.0))
        if not (math.isfinite(raw_w) and math.isfinite(raw_m)):
            raise ValueError(
                f"non-finite target weight for {code}: weight={raw_w}, multiplier={raw_m}"
            )
        w = raw_w * raw_m
        if w > 0:
            out[code] = out.get(code, 0.0) + w
    return out


target_df_to_weights = _target_df_to_weights


def weights_to_target_df(dt: pd.Timestamp, weights: Mapping[str, float]) -> pd.DataFrame:
    """Convert a weight mapping into a canonical target-weight DataFrame for date dt."""
    if not weights:
        return empty_target_df()
    return pd.DataFrame(
        [
            {
                "trade_date": dt,
                "security_code": code,
                "target_weight": float(weight),
                "exposure_multiplier": 1.0,
            }
            for code, weight in sorted(weights.items())
        ]
    )


def _resolve_profile_id(
    strategy_id: str,
    version: str,
    profile_paths: Mapping[str, Any],
    profile_map: Mapping[str, str] | None,
) -> str:
    key_str = f"{strategy_id}/{version}"
    pmap = profile_map or {}
    prof_id = pmap.get(key_str) or pmap.get(strategy_id)
    if prof_id is not None:
        return prof_id
    version_matched = [pid for pid in profile_paths if pid.endswith(f"_{version}")]
    return version_matched[0] if version_matched else next(iter(profile_paths.keys()), "fixture_v1")


def _load_sub_universe(
    profile: Any,
    instruments: pd.DataFrame,
    universe_memberships_path: Path | None,
) -> tuple[str | None, pd.DataFrame | None]:
    if profile is None or universe_memberships_path is None:
        return None, None
    raw_uni = str(profile.raw.get("universe", "")).strip()
    if not raw_uni or not universe_memberships_path.is_file():
        return None, None
    try:
        defn = load_universe_definition(universe_memberships_path, raw_uni)
        uni_frame = build_membership(
            instruments,
            universe_id=raw_uni,
            tradable_codes=defn["tradable_codes"],
            signal_only_codes=defn["signal_only_codes"],
            source_evidence_id=defn["source_evidence_id"],
            effective_from=defn["effective_from"],
        )
    except (KeyError, ValueError):
        return None, None
    for dcol in ("effective_from", "effective_to"):
        if dcol in uni_frame.columns and uni_frame[dcol].notna().any():
            uni_frame[dcol] = normalize_trade_date(uni_frame[dcol])
    return raw_uni, uni_frame


def _resolve_price_mode(strategy_id: str, card: Any, profile: Any) -> str:
    raw_pm = (
        str((profile.raw.get("signal") or {}).get("price_mode", "")).strip().lower()
        if profile
        else ""
    )
    if raw_pm in {"raw", "hfq"}:
        return raw_pm
    contract = classify_card(card.raw)
    return resolve_default_price_mode(
        strategy_id,
        family=card.family,
        contract_profile_id=contract.profile_id,
        strategy_meta=card.raw,
    )


def resolve_sub_strategies(
    *,
    policy: Any,
    registry: StrategyRegistry,
    instruments: pd.DataFrame,
    initial_capital: float,
    profile_map: Mapping[str, str] | None,
    universe_memberships_path: Path | None,
) -> list[SubStrategyState]:
    """Resolve component strategy runtimes, universes, price modes, and shadow accounts."""
    states: list[SubStrategyState] = []
    for spec in policy.strategy_weights:
        entry = registry.resolve(spec.strategy_id, spec.version)
        card = load_card(entry.card_path)
        profile_paths = entry.profile_paths or {}
        prof_id = _resolve_profile_id(spec.strategy_id, spec.version, profile_paths, profile_map)
        profile = (
            load_profile(
                profile_paths[prof_id],
                strategy_id=spec.strategy_id,
                strategy_version=spec.version,
                profile_id=prof_id,
            )
            if prof_id in profile_paths
            else None
        )
        runtime = build_runtime_spec(
            card,
            allocation=spec.weight,
            profile_id=prof_id,
            mode="backtest",
            profile=profile,
            strategy_entrypoint=entry.strategy_entrypoint,
        )
        uni_id, uni_frame = _load_sub_universe(profile, instruments, universe_memberships_path)
        price_mode = _resolve_price_mode(spec.strategy_id, card, profile)
        states.append(
            SubStrategyState(
                key=(spec.strategy_id, spec.version),
                strategy_id=spec.strategy_id,
                version=spec.version,
                weight=spec.weight,
                strategy_fn=entry.strategy,
                runtime=runtime,
                universe_id=uni_id,
                universe_frame=uni_frame,
                price_mode=price_mode,
                account=new_target_weight_account(initial_capital),
            )
        )
    return states


def evaluate_sub_strategy_signal(
    *,
    state: SubStrategyState,
    run_id: str,
    dt: pd.Timestamp,
    cutoff: pd.Timestamp,
    effective_from: pd.Timestamp,
    bounded_prices: pd.DataFrame,
    bounded_frames: dict[str, pd.DataFrame],
    instruments: pd.DataFrame,
    close_prices: Mapping[str, float],
) -> dict[str, float] | None:
    """Evaluate one component strategy at (dt, cutoff) and validate emitted intents.

    Returns a positive weight mapping if status is READY, otherwise None.
    """
    state.last_rebalance = dt
    context = DecisionContext(
        run_id=f"{run_id}_{state.strategy_id}",
        as_of_date=dt.date(),
        known_cutoff=cutoff.to_pydatetime(),
        decision_at=cutoff.to_pydatetime(),
        effective_from=effective_from.to_pydatetime(),
        mode="backtest",
        data_snapshot_id=run_id,
    )
    sub_frames = dict(bounded_frames)
    if state.universe_frame is not None:
        sub_frames["universe_membership"] = state.universe_frame
    data_view = StrategyDataView(
        bounded_prices,
        instruments,
        dt,
        cutoff,
        _dataset_frames=sub_frames,
        universe_id=state.universe_id,
        price_mode=state.price_mode,
    )
    p_state = state.account.state_view(dt, close_prices)
    res = _evaluate_strategy(
        state.strategy_fn,
        StrategyRequest(
            runtime=state.runtime,
            context=context,
            data=data_view,
            trigger="schedule",
            portfolio_state=p_state,
        ),
    )
    if res.status != "READY":
        return None
    valid_intents = res.intents
    if valid_intents is not None and not valid_intents.empty:
        validation = validate_intents(
            valid_intents,
            runtime=state.runtime,
            context=context,
            instruments=data_view.instrument_master(),
            cash_target_weight=(
                res.snapshot.cash_target_weight if res.snapshot is not None else None
            ),
            hard_risk_blocks=False,
        )
        if not validation.rejected.empty:
            reasons = validation.reason_codes or tuple(
                validation.rejected["rule_id"].astype(str).drop_duplicates()
            )
            raise ValueError(
                f"portfolio sub-strategy intent validation rejected "
                f"{state.strategy_id}/{state.version} on {dt.date()}: {reasons}"
            )
        valid_intents = validation.valid
    w_map: dict[str, float] = {}
    if valid_intents is not None and not valid_intents.empty:
        for item in valid_intents.itertuples(index=False):
            code = str(getattr(item, "security_code"))
            w = float(getattr(item, "target_weight")) * float(
                getattr(item, "exposure_multiplier", 1.0)
            )
            if w > 0:
                w_map[code] = w_map.get(code, 0.0) + w
    return w_map


def _dedup_positive_pit_navs(
    nav_history: list[tuple[pd.Timestamp, float]],
    dt_norm: pd.Timestamp,
) -> list[tuple[pd.Timestamp, float]]:
    by_date: dict[pd.Timestamp, float] = {}
    for d, raw_nav in nav_history:
        d_norm = normalize_trade_date(d)
        if pd.isna(d_norm) or d_norm >= dt_norm:
            continue
        nav_val = float(raw_nav)
        if not math.isfinite(nav_val) or nav_val <= 0.0:
            continue
        by_date[d_norm] = nav_val
    return sorted(by_date.items(), key=lambda item: item[0])


def compute_realized_ann_vol(
    portfolio_nav_history: list[tuple[pd.Timestamp, float]],
    dt: pd.Timestamp,
    vol_lookback: int,
) -> float | None:
    """Compute trailing annualized portfolio volatility strictly prior to dt."""
    dt_norm = normalize_trade_date(dt)
    if pd.isna(dt_norm):
        return None
    prior_pairs = _dedup_positive_pit_navs(portfolio_nav_history, dt_norm)
    prior_navs = [nav for _, nav in prior_pairs]
    if len(prior_navs) < 3:
        return None
    rets = (
        pd.Series(prior_navs, dtype=float)
        .pct_change(fill_method=None)
        .replace([np.inf, -np.inf], np.nan)
        .dropna()
        .tail(vol_lookback)
    )
    if len(rets) < 2:
        return None
    vol_val = float(rets.std(ddof=1) * math.sqrt(float(ASHARE_TRADING_DAYS_PER_YEAR)))
    return vol_val if math.isfinite(vol_val) and vol_val > 0.0 else None


def build_strategy_returns_pit(
    states: list[SubStrategyState],
    dt: pd.Timestamp,
    meta_lookback: int,
) -> pd.DataFrame | None:
    """Build point-in-time component return matrix strictly prior to dt."""
    dt_norm = normalize_trade_date(dt)
    if pd.isna(dt_norm):
        return None
    ret_cols: dict[tuple[str, str], pd.Series] = {}
    for state in states:
        prior_sub = _dedup_positive_pit_navs(state.nav_history, dt_norm)
        if len(prior_sub) >= 3:
            idx_dates = pd.DatetimeIndex([d for d, _ in prior_sub])
            sub_s = pd.Series([nav for _, nav in prior_sub], index=idx_dates, dtype=float)
            sub_r = (
                sub_s.pct_change(fill_method=None)
                .replace([np.inf, -np.inf], np.nan)
                .dropna()
                .tail(meta_lookback)
            )
            if not sub_r.empty:
                ret_cols[state.key] = sub_r
    return pd.DataFrame(ret_cols).sort_index() if ret_cols else None


def weights_changed_significantly(
    new_weights: Mapping[str, float],
    prev_weights: Mapping[str, float],
    tol: float = 1e-9,
) -> bool:
    """Return True if any security weight differs by more than tol."""
    for c in set(new_weights) | set(prev_weights):
        nv = float(new_weights.get(c, 0.0))
        pv = float(prev_weights.get(c, 0.0))
        if not (math.isfinite(nv) and math.isfinite(pv)):
            raise ValueError(f"non-finite weight comparison for {c}: new={nv}, prev={pv}")
        if abs(nv - pv) > tol:
            return True
    return False


def aggregate_day_weights(
    *,
    allocator: PortfolioAllocator,
    dt: pd.Timestamp,
    day_sub_targets: dict[tuple[str, str], dict[str, float]],
    instruments: pd.DataFrame,
    strategy_returns_pit: pd.DataFrame | None,
    realized_ann_vol: float | None,
    target_records: list[dict[str, Any]],
    breach_records: list[dict[str, Any]],
    prev_target_df: pd.DataFrame,
    any_sub_rebalanced: bool,
    dynamic_weighting: bool,
) -> tuple[bool, pd.DataFrame]:
    """Aggregate component targets, record breaches/targets, and decide next-day rebalance."""
    agg = allocator.aggregate(
        day_sub_targets,
        instrument_master=instruments,
        strategy_returns_pit=strategy_returns_pit,
        realized_ann_vol=realized_ann_vol,
        as_of_date=dt,
    )
    for code, weight in sorted(agg.target_weights.items()):
        target_records.append(
            {
                "trade_date": dt,
                "security_code": code,
                "target_weight": float(weight),
                "exposure_multiplier": 1.0,
                "raw_weight": float(agg.raw_weights.get(code, 0.0)),
                "status": agg.status,
            }
        )
    for breach in agg.breaches:
        breach_records.append(
            {
                "trade_date": dt,
                "rule_id": breach.rule_id,
                "scope": breach.scope,
                "observed_weight": float(breach.observed_weight),
                "limit_weight": float(breach.limit_weight),
                "action": breach.action,
            }
        )
    prev_target_weights = _target_df_to_weights(prev_target_df)
    weights_changed = dynamic_weighting and weights_changed_significantly(
        agg.target_weights, prev_target_weights
    )
    if agg.status in {"READY", "CAPPED"} and (any_sub_rebalanced or weights_changed):
        return True, weights_to_target_df(dt, agg.target_weights)
    return False, prev_target_df
