"""Orchestrator for the 4-stage L2 portfolio backtest pipeline."""

from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pandas as pd

from ...core.parsing import coerce_finite_int
from ...data.contracts import ETFDataProvider
from ...models import ExecutionScenario
from ...portfolio.aggregator import PortfolioAllocator, _coerce_bool, load_portfolio_policy
from ...registry import StrategyRegistry
from ...runner import _should_rebalance
from .alignment import (
    AlignedMarketData,
    align_market_data,
    build_point_in_time_frames,
    compute_decision_timestamps,
)
from .execution import (
    empty_target_df,
    extract_day_prices,
    new_target_weight_account,
    settle_account_day,
)
from .summary import write_backtest_artifacts
from .weights import (
    SubStrategyState,
    aggregate_day_weights,
    build_strategy_returns_pit,
    compute_realized_ann_vol,
    evaluate_sub_strategy_signal,
    resolve_sub_strategies,
    target_df_to_weights,
    weights_to_target_df,
)


def _resolve_run_dir(output_root: Path, run_id: str) -> Path:
    resolved_output_root = Path(output_root).expanduser().resolve()
    resolved_run_dir = (resolved_output_root / run_id).resolve()
    if (
        not resolved_run_dir.is_relative_to(resolved_output_root)
        or resolved_run_dir == resolved_output_root
    ):
        raise ValueError(f"run_id escapes output_root: {run_id}")
    return resolved_run_dir


def _extract_positive_nav(day_row: Mapping[str, Any]) -> float | None:
    raw_nav = day_row.get("nav")
    if (
        not isinstance(raw_nav, bool)
        and isinstance(raw_nav, (int, float))
        and math.isfinite(float(raw_nav))
        and float(raw_nav) > 0
    ):
        return float(raw_nav)
    return None


def _parse_lookback(
    cfg: Mapping[str, Any], keys: tuple[str, ...], default: int, minimum: int
) -> int:
    raw: Any = default
    for key in keys:
        if key in cfg:
            raw = cfg[key]
            break
    return coerce_finite_int(raw, default, minimum=minimum)


def _step_sub_strategies(
    *,
    states: list[SubStrategyState],
    market: AlignedMarketData,
    idx: int,
    dt: pd.Timestamp,
    day_bars: pd.DataFrame,
    open_prices: Mapping[str, float],
    close_prices: Mapping[str, float],
    run_id: str,
    exec_scenario: ExecutionScenario,
) -> tuple[dict[tuple[str, str], dict[str, float]], dict[tuple[str, str], float], bool]:
    day_sub_targets: dict[tuple[str, str], dict[str, float]] = {}
    day_sub_navs: dict[tuple[str, str], float] = {}
    any_sub_rebalanced = False
    bounded_prices: pd.DataFrame | None = None
    bounded_frames: dict[str, pd.DataFrame] | None = None
    next_dt = (
        market.trade_dates[idx + 1]
        if idx + 1 < len(market.trade_dates)
        else (dt + pd.offsets.BDay(1))
    )

    for state in states:
        sub_day_row, _ = settle_account_day(
            account=state.account,
            dt=dt,
            day_bars=day_bars,
            open_prices=open_prices,
            close_prices=close_prices,
            instruments=market.instruments,
            corporate_actions=market.corporate_actions,
            should_execute=idx > 0 and state.pending_rebalance,
            target_weights=target_df_to_weights(state.pending_target),
            run_id=f"{run_id}_{state.strategy_id}",
            strategy_id=state.strategy_id,
            strategy_version=state.version,
            scenario=exec_scenario,
        )
        sub_nav = _extract_positive_nav(sub_day_row)
        if sub_nav is not None:
            day_sub_navs[state.key] = sub_nav
        state.pending_rebalance = False

        if _should_rebalance(state.runtime, dt, state.last_rebalance, calendar=market.calendar):
            effective_from_ts, cutoff_ts, cutoff_utc = compute_decision_timestamps(
                dt, next_dt, day_bars
            )
            if bounded_prices is None or bounded_frames is None:
                bounded_prices, bounded_frames = build_point_in_time_frames(market, dt, cutoff_utc)
            w_map = evaluate_sub_strategy_signal(
                state=state,
                run_id=run_id,
                dt=dt,
                cutoff=cutoff_ts,
                effective_from=effective_from_ts,
                bounded_prices=bounded_prices,
                bounded_frames=bounded_frames,
                instruments=market.instruments,
                close_prices=close_prices,
            )
            if w_map is not None:
                state.last_weights = w_map
                state.pending_rebalance = True
                any_sub_rebalanced = True
                state.pending_target = weights_to_target_df(dt, w_map)
            # NO_REBALANCE / NO_SIGNAL / EMPTY_SIGNAL hold last target weights.
        day_sub_targets[state.key] = state.last_weights

    return day_sub_targets, day_sub_navs, any_sub_rebalanced


def run_portfolio_backtest(
    *,
    policy_path: Path,
    provider: ETFDataProvider,
    registry: StrategyRegistry,
    output_root: Path,
    run_id: str,
    start_date: str | None = None,
    end_date: str | None = None,
    initial_capital: float = 1_000_000.0,
    scenario: ExecutionScenario | None = None,
    profile_map: Mapping[str, str] | None = None,
    price_basis: str | None = None,
    universe_memberships_path: Path | None = None,
) -> dict[str, Any]:
    """Run an immutable multi-strategy portfolio backtest with net-order execution."""
    resolved_run_dir = _resolve_run_dir(output_root, run_id)
    policy = load_portfolio_policy(policy_path)
    allocator = PortfolioAllocator(policy)
    exec_scenario = scenario or ExecutionScenario(scenario_id="portfolio_backtest_next_open_v1")

    market = align_market_data(
        provider=provider,
        start_date=start_date,
        end_date=end_date,
        price_basis=price_basis,
    )
    sub_states = resolve_sub_strategies(
        policy=policy,
        registry=registry,
        instruments=market.instruments,
        initial_capital=initial_capital,
        profile_map=profile_map,
        universe_memberships_path=universe_memberships_path,
    )
    account = new_target_weight_account(initial_capital)

    overlay_cfg = policy.vol_target_overlay or {}
    crash_cap_cfg = policy.offensive_sleeve_crash_vol_cap or {}
    use_vol_overlay = _coerce_bool(overlay_cfg.get("enabled", False))
    use_crash_vol_cap = _coerce_bool(crash_cap_cfg.get("enabled", False))
    use_meta_weights = policy.allocation_mode in {"hrp", "inv_vol"}
    vol_lookback = _parse_lookback(overlay_cfg, ("vol_lookback", "lookback"), 20, 2)
    meta_lookback = _parse_lookback(policy.meta_weighting or {}, ("lookback",), 60, 5)
    crash_cap_lookback = max(
        _parse_lookback(crash_cap_cfg, ("vol_lookback",), 30, 5),
        _parse_lookback(crash_cap_cfg, ("ma_lookback",), 30, 5),
        _parse_lookback(crash_cap_cfg, ("short_return_lookback",), 10, 2) + 2,
    )
    returns_pit_lookback = max(meta_lookback, crash_cap_lookback)

    target_records: list[dict[str, Any]] = []
    breach_records: list[dict[str, Any]] = []
    exec_frames: list[pd.DataFrame] = []
    pending_target = empty_target_df()
    pending_rebalance = False
    portfolio_nav_history: list[tuple[pd.Timestamp, float]] = []

    for idx, dt in enumerate(market.trade_dates):
        day_bars = market.day_bars_map[dt]
        open_prices, close_prices = extract_day_prices(day_bars)

        day_nav_row, exec_records = settle_account_day(
            account=account,
            dt=dt,
            day_bars=day_bars,
            open_prices=open_prices,
            close_prices=close_prices,
            instruments=market.instruments,
            corporate_actions=market.corporate_actions,
            should_execute=idx > 0 and pending_rebalance,
            target_weights=target_df_to_weights(pending_target),
            run_id=run_id,
            strategy_id=policy.portfolio_id,
            strategy_version="portfolio",
            scenario=exec_scenario,
        )
        if not exec_records.empty:
            exec_frames.append(exec_records)

        day_sub_targets, day_sub_navs, any_sub_rebalanced = _step_sub_strategies(
            states=sub_states,
            market=market,
            idx=idx,
            dt=dt,
            day_bars=day_bars,
            open_prices=open_prices,
            close_prices=close_prices,
            run_id=run_id,
            exec_scenario=exec_scenario,
        )
        realized_ann_vol = (
            compute_realized_ann_vol(portfolio_nav_history, dt, vol_lookback)
            if use_vol_overlay
            else None
        )
        strategy_returns_pit = (
            build_strategy_returns_pit(sub_states, dt, returns_pit_lookback)
            if (use_meta_weights or use_crash_vol_cap)
            else None
        )
        pending_rebalance, pending_target = aggregate_day_weights(
            allocator=allocator,
            dt=dt,
            day_sub_targets=day_sub_targets,
            instruments=market.instruments,
            strategy_returns_pit=strategy_returns_pit,
            realized_ann_vol=realized_ann_vol,
            target_records=target_records,
            breach_records=breach_records,
            prev_target_df=pending_target,
            any_sub_rebalanced=any_sub_rebalanced,
            dynamic_weighting=use_vol_overlay or use_meta_weights or use_crash_vol_cap,
        )

        port_nav = _extract_positive_nav(day_nav_row)
        if port_nav is not None:
            portfolio_nav_history.append((dt, port_nav))
        for state in sub_states:
            if state.key in day_sub_navs:
                state.nav_history.append((dt, day_sub_navs[state.key]))

    return write_backtest_artifacts(
        run_dir=resolved_run_dir,
        run_id=run_id,
        portfolio_id=policy.portfolio_id,
        policy_path=policy_path,
        resolved_basis=market.resolved_basis,
        start_str=market.start_str,
        end_str=market.end_str,
        trading_days=len(market.trade_dates),
        initial_capital=initial_capital,
        account=account,
        sub_states=sub_states,
        target_records=target_records,
        breach_records=breach_records,
        exec_frames=exec_frames,
    )
