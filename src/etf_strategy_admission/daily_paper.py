"""Backward-compatible facade for daily forward paper controller."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .automated_governance import load_technical_evidence_set
from .config import StrategyAllocation
from .data.bundle import verify_bundle_manifest
from .data.contracts import ETFDataProvider
from .registry import StrategyRegistry
from .runtime.paper import scheduler as _scheduler
from .runtime.paper.portfolio_layer import _run_portfolio_layer
from .runtime.paper.scheduler import (
    DEFAULT_STRATEGIES,
    LEGACY_DECISION_TIMING_VERSION,
    POST_BUNDLE_KNOWN_AT_TIMING_VERSION,
    DailyPaperConfig,
    _artifact_id,
    _atomic_publish_job_manifest,
    _catalog_specs,
    _decision_timestamp,
    _eligibility_freeze_id,
    _ensure_book_config,
    _evaluate_strategy,
    _execution_window_start,
    _failed_strategy_result,
    _known_at,
    _resolve_json_artifact,
    _run_daily_paper_locked,
    _run_one_isolated,
    _shanghai_timestamp,
    _should_rebalance,
    _should_rebalance_forward,
    _state_dir_lock,
    _strategy_process_entry,
    _strict_bool,
    _to_utc_series,
    _trading_date,
    _write_terminal_job,
    load_daily_config,
)
from .runtime.paper.settlement import (
    _build_simulated_target_orders,
    _load_last_target,
    _materialize_initial_forward_recovery,
    _next_session,
    _settle_one_v4,
    _settle_pending_and_recover_gaps,
    synthesize_missing_corporate_actions_from_adj_factor,
)
from .runtime.state.forward import (
    ForwardState,
    ForwardStateCorruptionError,
    load_forward_daily_pnl,
    load_forward_state,
    read_forward_target,
    session_path,
    settle_forward_plan_v4,
    write_forward_plan_v4,
)


def _run_one(**kwargs: Any) -> dict[str, Any]:
    prev_eval = _scheduler._evaluate_strategy
    prev_sched = _scheduler._should_rebalance_forward
    _scheduler._evaluate_strategy = _evaluate_strategy
    _scheduler._should_rebalance_forward = _should_rebalance_forward
    try:
        return _scheduler._run_one(**kwargs)
    finally:
        _scheduler._evaluate_strategy = prev_eval
        _scheduler._should_rebalance_forward = prev_sched


def run_daily_paper(
    config: DailyPaperConfig,
    *,
    provider: ETFDataProvider,
    registry: StrategyRegistry,
    target_date: str = "auto",
    state_dir: Path | None = None,
    report_dir: Path | None = None,
    job_id: str | None = None,
    forward_eligibility: Path | None = None,
    data_policy: Path | None = None,
    release_manifest: Path | None = None,
    data_bundle_root: Path | None = None,
    technical_evidence_set: Path | None = None,
    strategy_filter: tuple[str, ...] | None = None,
    portfolio_policy: Path | None = None,
) -> dict[str, Any]:
    from .governance import persist_data_policy_receipt, verify_data_policy

    prev_eval = _scheduler._evaluate_strategy
    prev_sched = _scheduler._should_rebalance_forward
    prev_verify = _scheduler.verify_bundle_manifest
    _scheduler._evaluate_strategy = _evaluate_strategy
    _scheduler._should_rebalance_forward = _should_rebalance_forward
    _scheduler.verify_bundle_manifest = verify_bundle_manifest
    try:
        return _scheduler.run_daily_paper(
            config,
            provider=provider,
            registry=registry,
            target_date=target_date,
            state_dir=state_dir,
            report_dir=report_dir,
            job_id=job_id,
            forward_eligibility=forward_eligibility,
            data_policy=data_policy,
            release_manifest=release_manifest,
            data_bundle_root=data_bundle_root,
            technical_evidence_set=technical_evidence_set,
            strategy_filter=strategy_filter,
            portfolio_policy=portfolio_policy,
            technical_evidence_loader=load_technical_evidence_set,
            data_policy_verifier=verify_data_policy,
            data_policy_receipt_persister=persist_data_policy_receipt,
        )
    finally:
        _scheduler._evaluate_strategy = prev_eval
        _scheduler._should_rebalance_forward = prev_sched
        _scheduler.verify_bundle_manifest = prev_verify


__all__ = [
    "DEFAULT_STRATEGIES",
    "DailyPaperConfig",
    "ForwardState",
    "ForwardStateCorruptionError",
    "LEGACY_DECISION_TIMING_VERSION",
    "POST_BUNDLE_KNOWN_AT_TIMING_VERSION",
    "StrategyAllocation",
    "_artifact_id",
    "_atomic_publish_job_manifest",
    "_build_simulated_target_orders",
    "_catalog_specs",
    "_decision_timestamp",
    "_eligibility_freeze_id",
    "_ensure_book_config",
    "_evaluate_strategy",
    "_execution_window_start",
    "_failed_strategy_result",
    "_known_at",
    "_load_last_target",
    "_materialize_initial_forward_recovery",
    "_next_session",
    "_resolve_json_artifact",
    "_run_daily_paper_locked",
    "_run_one",
    "_run_one_isolated",
    "_run_portfolio_layer",
    "_settle_one_v4",
    "_settle_pending_and_recover_gaps",
    "_shanghai_timestamp",
    "_should_rebalance",
    "_should_rebalance_forward",
    "_state_dir_lock",
    "_strategy_process_entry",
    "_strict_bool",
    "_to_utc_series",
    "_trading_date",
    "_write_terminal_job",
    "load_daily_config",
    "load_forward_daily_pnl",
    "load_forward_state",
    "read_forward_target",
    "run_daily_paper",
    "session_path",
    "settle_forward_plan_v4",
    "synthesize_missing_corporate_actions_from_adj_factor",
    "write_forward_plan_v4",
]
