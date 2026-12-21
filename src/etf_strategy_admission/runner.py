"""Admission runner for ETF target-weight strategies."""

from __future__ import annotations

import math
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .accounting import TargetWeightAccount, assert_accounting_invariants
from .accounting.target_weight import deduplicate_day_corporate_actions
from .artifacts import (
    artifact_hashes,
    base_manifest,
    prepare_run,
    publish_run,
    sha256_file,
    sha256_json,
    write_json,
)
from .cards import load_card
from .config import AdmissionConfig, StrategyAllocation
from .data.catalog import DataCatalog, DatasetSpec, load_dataset_specs
from .data.contracts import (
    ETFDataProvider,
    upgrade_instrument_master,
    validate_instrument_master,
    validate_price_panel,
)
from .data.requirements import load_data_requirements
from .data.views import StrategyDataView
from .decision import build_decision_table
from .dependency.equivalence import verify_equivalence_claim
from .dependency.lock import load_lock
from .evaluation import build_evaluation_freeze
from .execution import execute_rebalance
from .intent.models import IntentValidationResult, empty_intent_frame
from .intent.validation import validate_intents
from .models import DecisionContext, ExecutionScenario
from .periodic import longitudinal_board
from .profiles import load_profile
from .registry import StrategyRegistry
from .review import (
    capacity_board,
    combo_marginal,
    combo_marginal_grid,
    cross_border_stale_board,
    etf_exposure_board,
    execution_board,
    gate_counterfactual_board,
    gate_review_board,
    period_board,
    pnl_overlap,
    premium_discount_board,
    product_quality_board,
    regime_review_board,
    relative_value_episode_board,
    single_strategy_board,
    tracking_error_board,
    trial_census_board,
    weight_overlap,
    yearly_board,
)
from .rules import compile_evaluation_rule_board, load_rules
from .runtime_spec import RuntimeSpec, build_runtime_spec
from .strategy_api import StrategyRequest
from .taxonomy import classify_card, contract_to_row

HISTORICAL_T_CLOSE_TIMING_VERSION = "historical_t_close_1600/v1"
BUNDLE_KNOWN_AT_TIMING_VERSION = "bundle_known_at/v1"


def evaluate_config(
    config: AdmissionConfig,
    *,
    project_root: Path,
    provider: ETFDataProvider,
    registry: StrategyRegistry,
) -> Path:
    """Run every configured scenario and publish one immutable run.

    All scenarios are independent counterfactual accounts. The primary
    scenario is the only scenario that contributes to the admission decision.
    """
    output_root = config.output_root
    if not output_root.is_absolute():
        output_root = project_root / output_root
    resolved_root = output_root.resolve()
    resolved_final = (resolved_root / config.run_id).resolve()
    if not resolved_final.is_relative_to(resolved_root) or resolved_final == resolved_root:
        raise ValueError(f"run_id escapes output_root: {config.run_id}")
    staging, final = prepare_run(output_root, config.run_id)
    config_hash = sha256_json(asdict(config))
    try:
        catalog_path = project_root / "config" / "data_catalog.yaml"
        datasets = (
            load_dataset_specs(catalog_path)
            if catalog_path.exists()
            else (
                DatasetSpec(
                    "etf_instrument_master",
                    "etf_instrument_master/1.0",
                    "effective_interval",
                ),
                DatasetSpec("etf_market_daily", "etf_market_daily/1.0", "T_close"),
            )
        )
        if config.decision_rule_set == "etf_decision_rules/2.0":
            datasets = tuple(
                DatasetSpec(
                    dataset.logical_name,
                    "etf_instrument_master/2.0"
                    if dataset.logical_name == "etf_instrument_master"
                    else dataset.schema_version,
                    dataset.known_at_rule,
                    dataset.producer,
                    dataset.uri,
                    dataset.required_columns,
                    dataset.optional,
                )
                for dataset in datasets
            )
        catalog = DataCatalog(provider, datasets=datasets)
        data_frames = catalog.load_frames(config.start, config.end)
        instruments = data_frames["etf_instrument_master"]
        rules = (
            load_rules(project_root, config.decision_rule_set)
            if config.decision_rule_set == "etf_decision_rules/2.0"
            else None
        )
        if rules is not None:
            instruments = upgrade_instrument_master(instruments)
            data_frames["etf_instrument_master"] = instruments
        prices = data_frames["etf_market_daily"]
        validate_instrument_master(instruments, version="2.0" if rules is not None else "1.0")
        validate_price_panel(prices)
        prices = prices.copy()
        prices["trade_date"] = pd.to_datetime(prices["trade_date"])
        data_frames["etf_market_daily"] = prices
        snapshot = catalog.freeze(config.start, config.end, frames=data_frames)
        write_json(staging / "data_snapshot.json", asdict(snapshot))
        write_json(staging / "config_snapshot.json", asdict(config))
        if rules is not None:
            write_json(staging / "ruleset_snapshot.json", rules.payload())

        calendar = pd.DatetimeIndex(sorted(pd.to_datetime(prices["trade_date"]).unique()))
        benchmark = _load_benchmark_returns(provider, config, calendar)
        primary_daily: list[pd.DataFrame] = []
        primary_holdings: list[pd.DataFrame] = []
        scenario_boards: list[pd.DataFrame] = []
        scenario_execution_boards: list[pd.DataFrame] = []
        primary_period_boards: list[pd.DataFrame] = []
        primary_yearly_boards: list[pd.DataFrame] = []
        primary_exposure_boards: list[pd.DataFrame] = []
        primary_capacity_boards: list[pd.DataFrame] = []
        primary_gate_boards: list[pd.DataFrame] = []
        trial_boards: list[pd.DataFrame] = []
        intent_risk_boards: list[pd.DataFrame] = []
        engineering_rows: list[dict[str, object]] = []
        evaluation_contract_rows: list[dict[str, str]] = []

        for allocation in config.allocations:
            registered = registry.resolve(allocation.strategy_id, allocation.version)
            card = load_card(registered.card_path)
            contract = classify_card(card.raw)
            base_portfolio_status, base_portfolio_reason = (
                _validate_base_portfolio(
                    config.base_portfolio,
                    project_root=project_root,
                )
                if rules is not None and contract.profile_id == "diversifier"
                else ("NOT_APPLICABLE", "")
            )
            evaluation_contract_rows.append(
                contract_to_row(
                    strategy_id=allocation.strategy_id,
                    strategy_version=allocation.version,
                    contract=contract,
                    strategy_family=card.family,
                )
            )
            profile_path = registered.profile_path(allocation.profile_id)
            if profile_path is None:
                legacy_profile_path = (
                    project_root
                    / "config"
                    / "strategy_profiles"
                    / (f"{allocation.strategy_id}.{allocation.profile_id}.yaml")
                )
                profile_path = legacy_profile_path if legacy_profile_path.exists() else None
            profile = (
                load_profile(
                    profile_path,
                    strategy_id=allocation.strategy_id,
                    strategy_version=allocation.version,
                    profile_id=allocation.profile_id,
                )
                if profile_path is not None and profile_path.exists()
                else None
            )
            strategy_dir = staging / "strategies" / allocation.strategy_id
            strategy_dir.mkdir(parents=True, exist_ok=True)
            if rules is not None:
                freeze = build_evaluation_freeze(
                    run_id=config.run_id,
                    strategy_id=allocation.strategy_id,
                    strategy_version=allocation.version,
                    card_sha256=card.sha256,
                    profile_sha256=profile.sha256 if profile is not None else "",
                    rule_set_id=rules.rule_set_id,
                    rule_set_sha256=rules.sha256,
                    metrics_version=rules.metrics_version,
                    period_spec={label: [start, end] for label, start, end in config.periods},
                    dependency_lock_sha256=_dependency_version(project_root),
                    data_snapshot_sha256=snapshot.fingerprint,
                    base_portfolio=config.base_portfolio,
                )
                write_json(strategy_dir / "evaluation_freeze_record.json", freeze.payload())
            _validate_card_evidence(
                card,
                project_root=project_root,
                bundle_root=registered.bundle_root,
            )
            requirements = (
                load_data_requirements(
                    registered.data_requirements_path,
                    strategy_id=allocation.strategy_id,
                    strategy_version=allocation.version,
                )
                if registered.data_requirements_path is not None
                else None
            )
            if requirements is not None:
                requirement_issues = requirements.validate(frames=data_frames)
                catalog_names = {dataset.logical_name for dataset in datasets}
                aliases = {"prices": "etf_market_daily", "market_daily": "etf_market_daily"}
                requirement_issues.extend(
                    f"{dataset}:unknown_catalog_dataset"
                    for dataset in requirements.dataset_fields
                    if aliases.get(dataset, dataset) not in catalog_names
                )
                if profile is not None:
                    requirement_issues.extend(
                        f"{dataset}:profile_required_dataset_unavailable"
                        for dataset in profile.required_datasets
                        if dataset not in data_frames or data_frames[dataset].empty
                    )
                    requirement_issues.extend(
                        f"{dataset}:unknown_catalog_dataset"
                        for dataset in profile.required_datasets
                        if dataset not in catalog_names
                    )
                    requirement_issues.extend(
                        _profile_history_issues(profile.required_history_sessions, data_frames)
                    )
                write_json(
                    staging
                    / "strategies"
                    / allocation.strategy_id
                    / "data_requirements_validation.json",
                    {
                        "status": "BLOCK" if requirement_issues else "PASS",
                        "issues": requirement_issues,
                    },
                )
                if requirement_issues:
                    if rules is None:
                        raise ValueError(
                            "data requirements blocked "
                            f"{allocation.strategy_id}: {requirement_issues}"
                        )
                    blocked_runtime = build_runtime_spec(
                        card,
                        allocation=allocation.allocation,
                        profile_id=allocation.profile_id,
                        mode=config.mode,
                        profile=profile,
                        data_requirements_sha256=requirements.sha256 if requirements else "",
                        strategy_entrypoint=registered.strategy_entrypoint,
                    )
                    write_json(strategy_dir / "runtime_spec.json", asdict(blocked_runtime))
                    engineering_rows.append(
                        {
                            **contract_to_row(
                                strategy_id=allocation.strategy_id,
                                strategy_version=allocation.version,
                                contract=contract,
                                strategy_family=card.family,
                            ),
                            "engineering_status": "DATA_BLOCKED",
                            "data_status": "BLOCK",
                            "benchmark_status": benchmark["status"],
                            "equivalence_status": str(
                                card.raw.get("evidence", {}).get("equivalence_status", "pending")
                            ),
                            "source_evidence_id": str(
                                card.raw.get("evidence", {}).get("source_evidence_id", "")
                            ),
                            "blocked_reason_codes": ";".join(requirement_issues),
                            "base_portfolio_status": base_portfolio_status,
                            "base_portfolio_reason": base_portfolio_reason,
                        }
                    )
                    # Preserve a complete, evidence-only artifact shape for
                    # a blocked strategy.  No synthetic PnL is created; the
                    # empty boards make the DataBlocked decision auditable.
                    empty_daily = pd.DataFrame()
                    empty_holdings = pd.DataFrame()
                    for blocked_scenario in config.scenarios:
                        blocked_board = single_strategy_board(
                            empty_daily,
                            strategy_id=allocation.strategy_id,
                            strategy_version=allocation.version,
                            scenario_id=blocked_scenario.scenario_id,
                            holdings=empty_holdings,
                        ).assign(
                            requested_role=card.requested_role,
                            scenario_role=blocked_scenario.scenario_role,
                        )
                        blocked_execution = execution_board(
                            pd.DataFrame(),
                            strategy_id=allocation.strategy_id,
                            strategy_version=allocation.version,
                            scenario_id=blocked_scenario.scenario_id,
                        ).assign(scenario_role=blocked_scenario.scenario_role)
                        scenario_boards.append(blocked_board)
                        scenario_execution_boards.append(blocked_execution)
                    blocked_risk = pd.DataFrame(
                        [
                            {
                                "strategy_id": allocation.strategy_id,
                                "strategy_version": allocation.version,
                                "intent_id": "",
                                "result": "RISK_BLOCKED",
                                "rule_id": "DATA_REQUIREMENTS",
                                "reason_code": ";".join(requirement_issues),
                                "evidence_status": "blocked",
                                "scenario_id": config.primary_scenario,
                            }
                        ]
                    )
                    intent_risk_boards.append(blocked_risk)
                    continue
            runtime = build_runtime_spec(
                card,
                allocation=allocation.allocation,
                profile_id=allocation.profile_id,
                mode=config.mode,
                profile=profile,
                data_requirements_sha256=requirements.sha256 if requirements else "",
                strategy_entrypoint=registered.strategy_entrypoint,
            )
            write_json(strategy_dir / "runtime_spec.json", asdict(runtime))
            if profile is not None:
                write_json(
                    strategy_dir / "profile_snapshot.json",
                    {
                        "profile_id": profile.profile_id,
                        "sha256": profile.sha256,
                        "raw": profile.raw,
                    },
                )
            if requirements is not None:
                write_json(
                    strategy_dir / "data_requirements_snapshot.json",
                    {
                        "sha256": requirements.sha256,
                        "raw": requirements.raw,
                    },
                )

            primary_board: pd.DataFrame | None = None
            primary_execution_board: pd.DataFrame | None = None
            primary_scenario_daily: pd.DataFrame | None = None
            primary_scenario_holdings: pd.DataFrame | None = None
            for scenario in config.scenarios:
                if scenario.execution_model not in runtime.allowed_execution_models:
                    raise ValueError(
                        f"scenario execution model is not allowed by card: "
                        f"{runtime.strategy_id}/{scenario.execution_model}"
                    )
                scenario_dir = strategy_dir / "scenarios" / scenario.scenario_id
                scenario_dir.mkdir(parents=True, exist_ok=True)
                result = _run_strategy_scenario(
                    allocation=allocation,
                    runtime=runtime,
                    strategy=registered.strategy,
                    strategy_family=card.family,
                    contract_profile_id=contract.profile_id,
                    provider=provider,
                    instruments=instruments,
                    prices=prices,
                    data_frames=data_frames,
                    allowed_fields=requirements.dataset_fields if requirements else None,
                    calendar=calendar,
                    snapshot_id=snapshot.snapshot_id,
                    config=config,
                    scenario=scenario,
                    benchmark=benchmark,
                    rejection_path=scenario_dir / "intent_rejections.parquet",
                )
                if not result.holdings.empty:
                    result.holdings = result.holdings.merge(
                        instruments[
                            [
                                "security_code",
                                "sleeve",
                                "tracking_index_id",
                                "clone_group_id",
                            ]
                        ],
                        on="security_code",
                        how="left",
                        validate="many_to_one",
                    )
                _write_scenario_outputs(scenario_dir, result)
                if not result.risk_board.empty:
                    intent_risk_boards.append(
                        result.risk_board.assign(
                            scenario_id=scenario.scenario_id,
                            strategy_id=runtime.strategy_id,
                            strategy_version=runtime.strategy_version,
                        )
                    )
                board = single_strategy_board(
                    result.daily,
                    strategy_id=runtime.strategy_id,
                    strategy_version=runtime.strategy_version,
                    scenario_id=scenario.scenario_id,
                    holdings=result.holdings,
                ).assign(requested_role=runtime.role, scenario_role=scenario.scenario_role)
                exec_board = execution_board(
                    result.execution,
                    strategy_id=runtime.strategy_id,
                    strategy_version=runtime.strategy_version,
                    scenario_id=scenario.scenario_id,
                ).assign(scenario_role=scenario.scenario_role)
                scenario_boards.append(board)
                scenario_execution_boards.append(exec_board)
                if scenario.scenario_id == config.primary_scenario:
                    primary_board = board
                    primary_execution_board = exec_board
                    primary_scenario_daily = result.daily.assign(
                        strategy_id=runtime.strategy_id,
                        strategy_version=runtime.strategy_version,
                        scenario_id=scenario.scenario_id,
                    )
                    primary_scenario_holdings = result.holdings.assign(
                        strategy_id=runtime.strategy_id,
                        strategy_version=runtime.strategy_version,
                        scenario_id=scenario.scenario_id,
                    )
                    _write_primary_outputs(strategy_dir, result)
                    periods = {label: (start, end) for label, start, end in config.periods} or {
                        "research": (config.start, config.end)
                    }
                    period_frame = period_board(result.daily, periods).assign(
                        strategy_id=runtime.strategy_id,
                        strategy_version=runtime.strategy_version,
                        scenario_id=scenario.scenario_id,
                    )
                    yearly_frame = yearly_board(result.daily).assign(
                        strategy_id=runtime.strategy_id,
                        strategy_version=runtime.strategy_version,
                        scenario_id=scenario.scenario_id,
                    )
                    exposure_frame = etf_exposure_board(result.holdings).assign(
                        strategy_id=runtime.strategy_id,
                        strategy_version=runtime.strategy_version,
                    )
                    capacity_frame = capacity_board(result.execution).assign(
                        scenario_id=scenario.scenario_id,
                    )
                    gate_frame = gate_review_board(result.intents).assign(
                        scenario_id=scenario.scenario_id,
                    )
                    census_frame = trial_census_board(
                        card,
                        observations=result.intents,
                        trial_matrix=_load_trial_matrix(card, project_root, registered.bundle_root),
                    )
                    primary_period_boards.append(period_frame)
                    primary_yearly_boards.append(yearly_frame)
                    primary_exposure_boards.append(exposure_frame)
                    primary_capacity_boards.append(capacity_frame)
                    primary_gate_boards.append(gate_frame)
                    trial_boards.append(census_frame)
                    engineering_rows.append(
                        {
                            "strategy_id": runtime.strategy_id,
                            "strategy_version": runtime.strategy_version,
                            **contract_to_row(
                                strategy_id=runtime.strategy_id,
                                strategy_version=runtime.strategy_version,
                                contract=contract,
                                strategy_family=card.family,
                            ),
                            "engineering_status": (
                                "DATA_BLOCKED" if result.blocked_reason_codes else "PASS"
                            ),
                            "data_status": (
                                "BLOCK" if result.blocked_reason_codes else benchmark["status"]
                            ),
                            "benchmark_status": benchmark["status"],
                            "equivalence_status": str(
                                card.raw.get("evidence", {}).get("equivalence_status", "pending")
                            ),
                            "source_evidence_id": str(
                                card.raw.get("evidence", {}).get("source_evidence_id", "")
                            ),
                            "blocked_reason_codes": ";".join(result.blocked_reason_codes),
                            "base_portfolio_status": base_portfolio_status,
                            "base_portfolio_reason": base_portfolio_reason,
                        }
                    )

            if primary_board is None or primary_execution_board is None:
                raise ValueError(f"primary scenario did not run: {allocation.strategy_id}")
            primary_daily.append(primary_scenario_daily)  # type: ignore[arg-type]
            primary_holdings.append(primary_scenario_holdings)  # type: ignore[arg-type]
        review_board = (
            pd.concat(scenario_boards, ignore_index=True) if scenario_boards else pd.DataFrame()
        )
        review_execution = (
            pd.concat(scenario_execution_boards, ignore_index=True)
            if scenario_execution_boards
            else pd.DataFrame()
        )
        review_board.to_csv(staging / "review_single_strategy_board.csv", index=False)
        review_execution.to_csv(staging / "review_execution_board.csv", index=False)
        period_review = (
            pd.concat(primary_period_boards, ignore_index=True)
            if primary_period_boards
            else pd.DataFrame()
        )
        yearly_review = (
            pd.concat(primary_yearly_boards, ignore_index=True)
            if primary_yearly_boards
            else pd.DataFrame()
        )
        exposure_review = (
            pd.concat(primary_exposure_boards, ignore_index=True)
            if primary_exposure_boards
            else pd.DataFrame()
        )
        capacity_review = (
            pd.concat(primary_capacity_boards, ignore_index=True)
            if primary_capacity_boards
            else pd.DataFrame()
        )
        gate_review = (
            pd.concat(primary_gate_boards, ignore_index=True)
            if primary_gate_boards
            else pd.DataFrame()
        )
        trial_review = (
            pd.concat(trial_boards, ignore_index=True) if trial_boards else pd.DataFrame()
        )
        intent_risk_review = (
            pd.concat(intent_risk_boards, ignore_index=True)
            if intent_risk_boards
            else pd.DataFrame()
        )
        engineering_review = pd.DataFrame(engineering_rows)
        evaluation_contract_review = _stamp_review(
            pd.DataFrame(evaluation_contract_rows),
            config,
            metrics_version=rules.metrics_version if rules is not None else "",
        )
        if rules is not None:
            for review_frame in (
                review_board,
                review_execution,
                period_review,
                yearly_review,
                exposure_review,
                capacity_review,
                gate_review,
                trial_review,
                intent_risk_review,
                engineering_review,
            ):
                review_frame["metrics_version"] = rules.metrics_version
        period_review.to_csv(staging / "period_board.csv", index=False)
        yearly_review.to_csv(staging / "yearly_board.csv", index=False)
        exposure_review.to_csv(staging / "etf_exposure_board.csv", index=False)
        capacity_review.to_csv(staging / "capacity_board.csv", index=False)
        gate_review.to_csv(staging / "gate_review_board.csv", index=False)
        trial_review.to_csv(staging / "trial_census_board.csv", index=False)
        intent_risk_review.to_csv(staging / "intent_risk_board.csv", index=False)
        evaluation_contract_review.to_csv(staging / "evaluation_contract_board.csv", index=False)
        portfolio = pd.concat(primary_daily, ignore_index=True) if primary_daily else pd.DataFrame()
        portfolio.to_parquet(staging / "all_strategy_daily_pnl.parquet", index=False)
        holdings = (
            pd.concat(primary_holdings, ignore_index=True) if primary_holdings else pd.DataFrame()
        )
        holdings.to_parquet(staging / "portfolio_holdings.parquet", index=False)
        portfolio_review_boards = _write_portfolio_review_outputs(
            staging,
            portfolio,
            holdings,
            prices,
            instruments,
            provider,
            config,
            regime_daily=data_frames.get("regime_daily"),
            nav_iopv=data_frames.get("etf_nav_iopv"),
            v2_rules=rules is not None,
            metrics_version=rules.metrics_version if rules is not None else "",
        )
        evaluation_rule_review = pd.DataFrame()
        if rules is not None:
            primary_intent_risk = intent_risk_review
            if "scenario_id" in primary_intent_risk:
                primary_intent_risk = primary_intent_risk[
                    primary_intent_risk["scenario_id"].astype(str).eq(config.primary_scenario)
                ]
            evaluation_rule_review = compile_evaluation_rule_board(
                single_board=review_board,
                period_board=period_review,
                execution_board=capacity_review,
                exposure_board=exposure_review,
                engineering_board=engineering_review,
                product_quality_board=portfolio_review_boards.get("product_quality"),
                trial_census_board=trial_review,
                intent_risk_board=primary_intent_risk,
                family_boards=portfolio_review_boards,
                rules=rules,
            )
            evaluation_rule_review["run_id"] = config.run_id
            evaluation_rule_review["schema_version"] = "evaluation_rule_board/2.0"
            evaluation_rule_review.to_csv(staging / "evaluation_rule_board.csv", index=False)
        decision_frame = build_decision_table(
            single_strategy_board=review_board,
            period_board=period_review,
            execution_board=capacity_review,
            exposure_board=exposure_review,
            engineering_board=engineering_review,
            gate_review_board=gate_review,
            trial_census_board=trial_review,
            rule_version=config.decision_rule_set,
            require_lockbox=True,
            lockbox_available=config.lockbox_available,
            dependency_version=_dependency_version(project_root),
            portfolio_review_boards=portfolio_review_boards,
            evaluation_rule_board=evaluation_rule_review,
            recommended_paper_allocations=rules.recommended_paper_allocations
            if rules is not None
            else None,
        )
        decisions = decision_frame.to_dict(orient="records")
        decision_frame.to_csv(staging / "decision_table.csv", index=False)
        write_json(
            staging / "result.json",
            {
                "run_id": config.run_id,
                "status": "COMPLETE",
                "primary_scenario": config.primary_scenario,
                "scenarios": [item.scenario_id for item in config.scenarios],
                "decisions": decisions,
            },
        )
        _write_report(staging / "report.md", decisions, config)
        manifest = base_manifest(config.run_id, config.mode, config_hash)
        manifest["data_snapshot"] = asdict(snapshot)
        manifest["primary_scenario"] = config.primary_scenario
        manifest["benchmark"] = {
            "benchmark_id": config.benchmark_id,
            "status": benchmark["status"],
            "definition": "provider.benchmark_returns or cash=0",
        }
        manifest["scenarios"] = [asdict(item) for item in config.scenarios]
        if rules is not None:
            manifest["rule_set"] = {
                "rule_set_id": rules.rule_set_id,
                "rule_set_sha256": rules.sha256,
                "metrics_version": rules.metrics_version,
            }
            manifest["instrument_master_schema"] = "etf_instrument_master/2.0"
        manifest["decisions"] = decisions
        write_json(
            staging / "run_status.json",
            {"run_id": config.run_id, "status": "COMPLETE", "errors": []},
        )
        manifest["artifacts"] = artifact_hashes(staging)
        write_json(staging / "manifest.json", manifest)
        publish_run(staging, final)
        return final
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


class _ScenarioResult:
    def __init__(
        self,
        *,
        intents: pd.DataFrame,
        execution: pd.DataFrame,
        daily: pd.DataFrame,
        holdings: pd.DataFrame,
        cash: pd.DataFrame,
        rebalance: pd.DataFrame,
        rejected: pd.DataFrame,
        risk_board: pd.DataFrame | None = None,
        snapshots: pd.DataFrame | None = None,
        blocked_reason_codes: tuple[str, ...] = (),
    ) -> None:
        self.intents = intents
        self.execution = execution
        self.daily = daily
        self.holdings = holdings
        self.cash = cash
        self.rebalance = rebalance
        self.rejected = rejected
        self.risk_board = risk_board if risk_board is not None else pd.DataFrame()
        self.snapshots = snapshots if snapshots is not None else pd.DataFrame()
        self.blocked_reason_codes = blocked_reason_codes


def _parse_known_at_utc(series: pd.Series) -> pd.Series:
    """
    Parse possibly mixed naive/tz-aware known_at values, localizing naive to Asia/Shanghai before
    UTC.
    """
    if series.empty:
        return pd.Series(dtype="datetime64[ns, UTC]", index=series.index)
    if pd.api.types.is_datetime64_any_dtype(series):
        if series.dt.tz is None:
            return series.dt.tz_localize("Asia/Shanghai").dt.tz_convert("UTC")
        return series.dt.tz_convert("UTC")
    parsed = pd.to_datetime(series, errors="coerce")
    if not parsed.isna().any() and pd.api.types.is_datetime64_any_dtype(parsed):
        if parsed.dt.tz is None:
            return parsed.dt.tz_localize("Asia/Shanghai").dt.tz_convert("UTC")
        return parsed.dt.tz_convert("UTC")

    def _one(val: object) -> pd.Timestamp:
        if val is None or pd.isna(val):
            return pd.NaT
        ts = pd.Timestamp(val)
        if pd.isna(ts):
            return pd.NaT
        if ts.tzinfo is None:
            return ts.tz_localize("Asia/Shanghai").tz_convert("UTC")
        return ts.tz_convert("UTC")

    return pd.Series([_one(v) for v in series], index=series.index, dtype="datetime64[ns, UTC]")


@dataclass(frozen=True)
class _PreparedFrame:
    kind: str
    frame: pd.DataFrame
    trade_dates_ns: Any = None
    known_at_ns: Any = None
    ex_dates: pd.Series | None = None
    known_at_utc: pd.Series | None = None


def _run_strategy_scenario(
    *,
    allocation: StrategyAllocation,
    runtime: RuntimeSpec,
    strategy: object,
    strategy_family: str = "",
    contract_profile_id: str = "",
    provider: ETFDataProvider,
    instruments: pd.DataFrame,
    prices: pd.DataFrame,
    data_frames: dict[str, pd.DataFrame],
    allowed_fields: dict[str, tuple[str, ...]] | None,
    calendar: pd.DatetimeIndex,
    snapshot_id: str,
    config: AdmissionConfig,
    scenario: ExecutionScenario,
    benchmark: dict[str, object],
    rejection_path: Path | None = None,
) -> _ScenarioResult:
    prices = prices.copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    prices = prices.sort_values("trade_date", kind="mergesort").reset_index(drop=True)
    prices_dates_ns = prices["trade_date"].to_numpy(dtype="datetime64[ns]")
    prices_known_ns = (
        _parse_known_at_utc(prices["known_at"])
        .dt.tz_convert("UTC")
        .dt.tz_localize(None)
        .to_numpy(dtype="datetime64[ns]")
        if "known_at" in prices.columns and not prices.empty
        else None
    )
    bars_by_date: dict[pd.Timestamp, pd.DataFrame] = {
        pd.Timestamp(dt): grp for dt, grp in prices.groupby("trade_date", sort=False)
    }
    close_by_date: dict[pd.Timestamp, dict[str, float]] = {
        dt: dict(zip(grp["security_code"], grp["close"], strict=False))
        for dt, grp in bars_by_date.items()
    }
    prepared_frames: dict[str, _PreparedFrame] = {}
    for _name, _frame in data_frames.items():
        _cur = _frame.copy()
        if "trade_date" in _cur.columns:
            _cur["trade_date"] = pd.to_datetime(_cur["trade_date"])
            _cur = _cur.sort_values("trade_date", kind="mergesort").reset_index(drop=True)
            _known_ns = (
                _parse_known_at_utc(_cur["known_at"])
                .dt.tz_convert("UTC")
                .dt.tz_localize(None)
                .to_numpy(dtype="datetime64[ns]")
                if "known_at" in _cur.columns and not _cur.empty
                else None
            )
            prepared_frames[_name] = _PreparedFrame(
                kind="trade_date",
                frame=_cur,
                trade_dates_ns=_cur["trade_date"].to_numpy(dtype="datetime64[ns]"),
                known_at_ns=_known_ns,
            )
        elif "ex_date" in _cur.columns:
            _ex_dt = pd.to_datetime(_cur["ex_date"], errors="coerce")
            _known_utc = (
                _parse_known_at_utc(_cur["known_at"])
                if "known_at" in _cur.columns and not _cur.empty
                else None
            )
            prepared_frames[_name] = _PreparedFrame(
                kind="ex_date",
                frame=_cur,
                ex_dates=_ex_dt,
                known_at_utc=_known_utc,
            )
        else:
            prepared_frames[_name] = _PreparedFrame(kind="static", frame=_cur)
    resolved_price_basis = str(getattr(provider, "price_basis", "qfq_legacy") or "qfq_legacy")
    ca_frame_orig = (
        _synthesize_missing_corporate_actions_from_adj_factor(
            data_frames.get("etf_market_daily"),
            data_frames.get("corporate_actions"),
            price_basis=resolved_price_basis,
        )
        if resolved_price_basis == "raw_with_adj_factor"
        else data_frames.get("corporate_actions")
    )
    if ca_frame_orig is not None:
        data_frames = dict(data_frames)
        data_frames["corporate_actions"] = ca_frame_orig
    ca_by_ex_date: dict[pd.Timestamp, pd.DataFrame] = {}
    if ca_frame_orig is not None and not ca_frame_orig.empty and "ex_date" in ca_frame_orig.columns:
        _ca_ex_norm = pd.to_datetime(ca_frame_orig["ex_date"], errors="coerce").dt.normalize()
        for _ex_dt_val, _ca_grp in ca_frame_orig.groupby(_ca_ex_norm, sort=False):
            if pd.notna(_ex_dt_val):
                ca_by_ex_date[pd.Timestamp(_ex_dt_val)] = deduplicate_day_corporate_actions(_ca_grp)
    account = TargetWeightAccount(capital_base=1_000_000.0)
    intent_frames: list[pd.DataFrame] = []
    rejected_frames: list[pd.DataFrame] = []
    execution_frames: list[pd.DataFrame] = []
    rebalance_rows: list[dict[str, object]] = []
    risk_boards: list[pd.DataFrame] = []
    snapshot_rows: list[dict[str, object]] = []
    blocked_reason_codes: list[str] = []
    previous_intents = empty_intent_frame()
    current_target: dict[str, float] = {}
    current_intent_id = f"{runtime.strategy_id}_{calendar[0].date().isoformat()}"
    last_scheduled_rebalance: pd.Timestamp | None = None
    explicit_price_mode = (
        str(runtime.signal_config.get("price_mode", "")).strip().lower()
        if isinstance(runtime.signal_config, dict)
        else ""
    )
    view_price_mode = (
        explicit_price_mode
        if explicit_price_mode in {"raw", "hfq"}
        else (
            "raw"
            if contract_profile_id == "relative_value"
            or strategy_family == "relative_value"
            or runtime.strategy_id == "etf_premium_discount"
            else "hfq"
        )
    )
    known_cutoffs = _historical_known_cutoffs(
        data_frames,
        calendar,
        timing_version=config.decision_timing_version,
    )
    for index, as_of in enumerate(calendar[:-1]):
        effective = calendar[index + 1]
        context = _context(
            config=config,
            as_of=as_of,
            effective=effective,
            snapshot_id=snapshot_id,
            known_cutoff=known_cutoffs[pd.Timestamp(as_of).normalize()],
        )
        scheduled = _should_rebalance(
            runtime,
            pd.Timestamp(as_of),
            last_scheduled_rebalance,
            calendar=calendar,
        )
        if scheduled:
            as_of_ts = pd.Timestamp(context.as_of_date)
            as_of_ns = np.datetime64(as_of_ts.value, "ns")
            cutoff_ts = pd.Timestamp(context.known_cutoff)
            cutoff_utc = (
                cutoff_ts.tz_localize("Asia/Shanghai").tz_convert("UTC")
                if cutoff_ts.tzinfo is None
                else cutoff_ts.tz_convert("UTC")
            )
            cutoff_ns = np.datetime64(cutoff_utc.tz_localize(None).value, "ns")
            p_pos = int(np.searchsorted(prices_dates_ns, as_of_ns, side="right"))
            bounded_prices = prices.iloc[:p_pos]
            if prices_known_ns is not None and p_pos > 0:
                pk_arr = prices_known_ns[:p_pos]
                pk_mask = np.isnat(pk_arr) | (pk_arr <= cutoff_ns)
                if not bool(pk_mask.all()):
                    bounded_prices = bounded_prices.loc[pk_mask]
            bounded_frames: dict[str, pd.DataFrame] = {}
            for name, pf in prepared_frames.items():
                if pf.kind == "trade_date":
                    pos = int(np.searchsorted(pf.trade_dates_ns, as_of_ns, side="right"))
                    sliced = pf.frame.iloc[:pos]
                    if pf.known_at_ns is not None and pos > 0:
                        k_arr = pf.known_at_ns[:pos]
                        # Preserve NaT rows so StrategyDataView fails closed on bad known_at.
                        k_mask = np.isnat(k_arr) | (k_arr <= cutoff_ns)
                        if not bool(k_mask.all()):
                            sliced = sliced.loc[k_mask]
                    bounded_frames[name] = sliced
                elif pf.kind == "ex_date":
                    assert pf.ex_dates is not None
                    mask = pf.ex_dates.le(as_of_ts)
                    if pf.known_at_utc is not None and not pf.frame.empty:
                        mask = mask & pf.known_at_utc.le(cutoff_utc)
                    bounded_frames[name] = pf.frame.loc[mask]
                else:
                    bounded_frames[name] = pf.frame
            data_view = StrategyDataView(
                bounded_prices,
                instruments,
                as_of_ts,
                pd.Timestamp(context.known_cutoff),
                _dataset_frames=bounded_frames,
                _allowed_fields=allowed_fields,
                price_mode=view_price_mode,
            )
            last_scheduled_rebalance = pd.Timestamp(as_of)
            as_of_close_map = dict(close_by_date.get(as_of_ts, {}))
            p_state = account.state_view(context.as_of_date, as_of_close_map)
            result = _evaluate_strategy(
                strategy,
                StrategyRequest(
                    runtime=runtime,
                    context=context,
                    data=data_view,
                    trigger="schedule",
                    portfolio_state=p_state,
                ),
            )
            if result.status == "DATA_BLOCKED":
                blocked_reason_codes.extend(result.reason_codes or ("STRATEGY_DATA_BLOCKED",))
                validation = validate_intents(
                    pd.DataFrame(),
                    runtime=runtime,
                    context=context,
                    instruments=data_view.instrument_master(),
                    previous_intents=previous_intents,
                    hard_risk_blocks=False,
                )
                current_target = {}
            elif result.status == "NO_REBALANCE":
                validation = validate_intents(
                    pd.DataFrame(),
                    runtime=runtime,
                    context=context,
                    instruments=data_view.instrument_master(),
                    previous_intents=previous_intents,
                    hard_risk_blocks=config.decision_rule_set == "etf_decision_rules/2.0",
                )
            else:
                validation = validate_intents(
                    result.intents,
                    runtime=runtime,
                    context=context,
                    instruments=data_view.instrument_master(),
                    previous_intents=previous_intents,
                    cash_target_weight=(
                        result.snapshot.cash_target_weight
                        if result.status == "READY" and result.snapshot is not None
                        else None
                    ),
                    hard_risk_blocks=config.decision_rule_set == "etf_decision_rules/2.0",
                )
            if validation.risk_board is not None and not validation.risk_board.empty:
                risk_boards.append(validation.risk_board)
            if result.snapshot is not None:
                snapshot_rows.append(result.snapshot.payload())
        else:
            result = None
            validation = validate_intents(
                pd.DataFrame(),
                runtime=runtime,
                context=context,
                instruments=instruments,
                previous_intents=previous_intents,
                hard_risk_blocks=config.decision_rule_set == "etf_decision_rules/2.0",
            )
        intent_rejected_today = not validation.rejected.empty
        if intent_rejected_today:
            rejected_frames.append(validation.rejected.copy())
            if rejection_path is not None:
                rejection_path.parent.mkdir(parents=True, exist_ok=True)
                pd.concat(rejected_frames, ignore_index=True).to_parquet(
                    rejection_path, index=False
                )
            if config.decision_rule_set != "etf_decision_rules/2.0":
                raise ValueError(
                    "intent validation rejected rows for "
                    f"{allocation.strategy_id}/{scenario.scenario_id}"
                )
            blocked_reason_codes.extend(
                validation.reason_codes
                or tuple(validation.rejected["rule_id"].astype(str).drop_duplicates())
            )
            validation = IntentValidationResult(
                valid=empty_intent_frame(),
                rejected=validation.rejected,
                warnings=validation.warnings,
                status="DATA_BLOCKED",
                reason_codes=validation.reason_codes,
                risk_board=validation.risk_board,
            )
            # Rules v2 rejection: HOLD existing target/positions; never clear to empty target.
        intent_frames.append(validation.valid)
        if not validation.valid.empty:
            non_empty_prev = [f for f in (previous_intents, validation.valid) if not f.empty]
            previous_intents = (
                pd.concat(non_empty_prev, ignore_index=True)
                if non_empty_prev
                else empty_intent_frame()
            )
        if (
            result is not None
            and result.status == "READY"
            and validation.valid.empty
            and not intent_rejected_today
        ):
            # An empty READY snapshot is an explicit clear-all instruction.
            current_target = {}
            current_intent_id = f"{runtime.strategy_id}_{context.as_of_date.isoformat()}"
        elif not validation.valid.empty:
            current_intent_id = str(validation.valid["intent_id"].iloc[0])
            current_target = {
                str(code): float(weight) * float(multiplier)
                for code, weight, multiplier in zip(
                    validation.valid["security_code"],
                    validation.valid["target_weight"],
                    validation.valid["exposure_multiplier"],
                    strict=True,
                )
            }
        intent_id = current_intent_id
        target = dict(current_target)
        as_of_key = pd.Timestamp(as_of)
        eff_key = pd.Timestamp(effective)
        current_close = dict(close_by_date.get(as_of_key, {}))
        _nb = bars_by_date.get(eff_key)
        next_bars = _nb.copy() if _nb is not None else prices.iloc[0:0].copy()
        account.on_session_start()
        if "corporate_actions" in data_frames:
            ca_frame = data_frames.get("corporate_actions")
            account.apply_corporate_actions(eff_key, ca_frame)
            day_ca = ca_by_ex_date.get(eff_key.normalize())
            if day_ca is not None and not day_ca.empty:
                ca_priority = {"cash_dividend": 0, "split": 1, "reverse_split": 1}
                ca_rows = sorted(
                    day_ca.itertuples(),
                    key=lambda r: ca_priority.get(
                        str(getattr(r, "action_type", "")).strip().lower(), 2
                    ),
                )
                for ca_row in ca_rows:
                    ca_code = str(getattr(ca_row, "security_code", getattr(ca_row, "code", "")))
                    if ca_code not in current_close or pd.isna(current_close[ca_code]):
                        continue
                    base_px = float(current_close[ca_code])
                    if not (base_px > 0 and math.isfinite(base_px)):
                        continue
                    atype = str(getattr(ca_row, "action_type", "")).strip().lower()
                    if atype == "cash_dividend":
                        div_ps = float(getattr(ca_row, "cash_per_share", 0.0) or 0.0)
                        if math.isfinite(div_ps) and div_ps > 0:
                            current_close[ca_code] = max(1e-6, base_px - div_ps)
                    elif atype in {"split", "reverse_split"}:
                        ratio = float(getattr(ca_row, "split_ratio", 1.0) or 1.0)
                        if math.isfinite(ratio) and ratio > 0:
                            current_close[ca_code] = base_px / ratio
        account.apply_delistings(pd.Timestamp(effective), instruments, current_close)
        should_execute = (
            scheduled
            and result is not None
            and result.status == "READY"
            and not intent_rejected_today
        )
        if should_execute:
            if scenario.execution_model == "next_open":
                next_open_prices = {
                    str(r.security_code): float(r.open)
                    for r in next_bars.itertuples(index=False)
                    if pd.notna(getattr(r, "open", None))
                    and math.isfinite(float(getattr(r, "open")))
                    and float(getattr(r, "open")) > 0
                }
                exec_valuation_prices = {**current_close, **next_open_prices}
            else:
                exec_valuation_prices = current_close
            current_nav = float(account.cash or 0.0) + sum(
                shares * account.effective_price(code, exec_valuation_prices)
                for code, shares in account.holdings.items()
            )
            execution = execute_rebalance(
                run_id=config.run_id,
                strategy_id=runtime.strategy_id,
                strategy_version=runtime.strategy_version,
                intent_id=intent_id,
                trade_date=pd.Timestamp(effective),
                current_prices=exec_valuation_prices,
                execution_bars=next_bars,
                target_weights=target,
                current_holdings=account.holdings,
                cash=float(account.cash or 0.0),
                scenario=scenario,
                nav=current_nav,
                instrument_master=instruments,
                locked_shares=account.locked_shares,
            )
            account.apply_execution(
                execution.records,
                execution.cash_after,
                execution.holdings_after,
                instrument_master=instruments,
            )
            exec_records = execution.records
            total_fees = execution.total_fees
            total_filled_notional = execution.total_filled_notional
        else:
            exec_records = pd.DataFrame()
            total_fees = 0.0
            total_filled_notional = 0.0
        close_prices = (
            prices[prices["trade_date"].eq(effective)].set_index("security_code")["close"].to_dict()
        )
        account.close_day(
            pd.Timestamp(effective),
            close_prices,
            target,
            exec_records,
            total_fees,
        )
        execution_frames.append(exec_records)
        rebalance_rows.append(
            {
                "trade_date": pd.Timestamp(effective),
                "intent_id": intent_id,
                "target_weight_sum": float(sum(target.values())),
                "filled_notional": total_filled_notional,
                "total_fees": total_fees,
                "scenario_id": scenario.scenario_id,
            }
        )
    daily = account.daily_pnl()
    if not daily.empty:
        daily = daily.copy()
        daily["run_id"] = config.run_id
        daily["schema_version"] = "daily_portfolio_pnl/1.0"
        daily["strategy_id"] = runtime.strategy_id
        daily["strategy_version"] = runtime.strategy_version
        daily["scenario_id"] = scenario.scenario_id
        daily["period_label"] = "research"
        if "nav_open" not in daily.columns:
            denom = 1.0 + daily["net_return"]
            daily["nav_open"] = daily["nav"].where(denom.ne(0.0), 0.0) / denom.where(
                denom.ne(0.0), 1.0
            )
        benchmark_frame = benchmark["returns"]
        if isinstance(benchmark_frame, pd.DataFrame) and not benchmark_frame.empty:
            daily = daily.merge(benchmark_frame, on="trade_date", how="left", validate="one_to_one")
        else:
            daily["benchmark_return"] = float("nan")
        daily["benchmark_status"] = benchmark["status"]
        daily["full_benchmark_excess"] = daily["net_return"] - daily["benchmark_return"]
        daily["capital_allocated"] = account.capital_base
        daily["capital_matched_excess"] = daily["full_benchmark_excess"]
        daily["target_tracking_error"] = daily["actual_target_drift"]
    assert_accounting_invariants(
        daily,
        cash_ledger=account.cash_frame(),
        holdings=account.holdings_frame(),
    )
    execution_frame = (
        pd.concat([f for f in execution_frames if not f.empty], ignore_index=True)
        if any(not f.empty for f in execution_frames)
        else pd.DataFrame()
    )
    rejected_frame = (
        pd.concat(rejected_frames, ignore_index=True) if rejected_frames else pd.DataFrame()
    )
    return _ScenarioResult(
        intents=(
            pd.concat([f for f in intent_frames if not f.empty], ignore_index=True)
            if any(not f.empty for f in intent_frames)
            else pd.DataFrame()
        ),
        execution=execution_frame,
        daily=daily,
        holdings=account.holdings_frame(),
        cash=account.cash_frame(),
        rebalance=pd.DataFrame(rebalance_rows),
        rejected=rejected_frame,
        risk_board=pd.concat(risk_boards, ignore_index=True) if risk_boards else pd.DataFrame(),
        snapshots=pd.DataFrame(snapshot_rows),
        blocked_reason_codes=tuple(dict.fromkeys(blocked_reason_codes)),
    )


def _evaluate_strategy(strategy: object, request: StrategyRequest):
    """Invoke the new function contract (legacy adapters return DataFrames)."""
    if not callable(strategy):
        raise TypeError("registered strategy entrypoint is not callable")
    result = strategy(request)  # type: ignore[operator]
    if hasattr(result, "intents") and hasattr(result, "status"):
        return result
    from .intent.models import IntentBuildResult

    if isinstance(result, pd.DataFrame):
        from .intent.models import build_intent_snapshot

        snapshot = build_intent_snapshot(
            result,
            strategy_id=request.runtime.strategy_id,
            strategy_version=request.runtime.strategy_version,
            intent_id=str(result["intent_id"].iloc[0])
            if "intent_id" in result and not result.empty
            else f"{request.runtime.strategy_id}_{request.context.as_of_date.isoformat()}",
            as_of_date=request.context.as_of_date,
            universe_snapshot_id=request.context.data_snapshot_id,
            profile_id=request.runtime.profile_id,
            runtime_spec_hash=request.runtime.runtime_spec_hash,
        )
        return IntentBuildResult(intents=result, observations=result, snapshot=snapshot)
    raise TypeError("strategy entrypoint must return IntentBuildResult")


def _should_rebalance(
    runtime: RuntimeSpec,
    as_of: pd.Timestamp,
    previous: pd.Timestamp | None,
    *,
    calendar: pd.DatetimeIndex | None = None,
) -> bool:
    rebalance = runtime.signal_config.get("rebalance", {})
    cadence = str(rebalance.get("type", "daily")) if isinstance(rebalance, dict) else "daily"
    if (
        isinstance(rebalance, dict)
        and rebalance.get("hold_days") is not None
        and previous is not None
    ):
        hold_days = int(rebalance["hold_days"])
        if hold_days < 1:
            raise ValueError("rebalance hold_days must be >= 1")
        if calendar is not None and len(calendar) > 0:
            normalized_cal = pd.DatetimeIndex(calendar).normalize()
            elapsed_sessions = int(
                (
                    (normalized_cal > previous.normalize()) & (normalized_cal <= as_of.normalize())
                ).sum()
            )
            if elapsed_sessions < hold_days:
                return False
        elif (as_of - previous).days < hold_days:
            return False
    if cadence == "daily":
        return True
    if cadence == "weekly":
        if isinstance(rebalance, dict) and rebalance.get("weekday") is not None:
            # Profiles use the human weekday convention 1=Monday ... 7=Sunday.
            target_weekday = int(rebalance["weekday"]) - 1
            if as_of.weekday() != target_weekday:
                return False
        if previous is None:
            return True
        as_of_iso = as_of.isocalendar()
        prev_iso = previous.isocalendar()
        return (as_of_iso.year, as_of_iso.week) != (prev_iso.year, prev_iso.week)
    if cadence == "monthly":
        return previous is None or (as_of.year, as_of.month) != (previous.year, previous.month)
    raise ValueError(f"unsupported strategy rebalance cadence: {cadence}")


def _load_benchmark_returns(
    provider: ETFDataProvider, config: AdmissionConfig, calendar: pd.DatetimeIndex
) -> dict[str, object]:
    if config.benchmark_id == "cash":
        return {
            "status": "PASS",
            "returns": pd.DataFrame({"trade_date": calendar, "benchmark_return": 0.0}),
        }
    loader = getattr(provider, "benchmark_returns", None)
    if loader is None:
        return {"status": "BLOCK", "returns": pd.DataFrame()}
    frame = loader(config.benchmark_id, config.start, config.end)
    if not isinstance(frame, pd.DataFrame) or not {"trade_date", "benchmark_return"}.issubset(
        frame.columns
    ):
        return {"status": "BLOCK", "returns": pd.DataFrame()}
    frame = frame[["trade_date", "benchmark_return"]].copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    return {
        "status": "PASS"
        if frame["benchmark_return"].notna().all()
        and set(calendar).issubset(set(frame["trade_date"]))
        else "BLOCK",
        "returns": frame,
    }


def _write_portfolio_review_outputs(
    staging: Path,
    daily: pd.DataFrame,
    holdings: pd.DataFrame,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    provider: ETFDataProvider,
    config: AdmissionConfig,
    regime_daily: pd.DataFrame | None = None,
    nav_iopv: pd.DataFrame | None = None,
    v2_rules: bool = False,
    metrics_version: str = "",
) -> dict[str, pd.DataFrame]:
    """Persist ETF-specific and cross-strategy boards and return them to Decision."""
    strategy_keys = list(
        daily[["strategy_id", "strategy_version"]].drop_duplicates().itertuples(index=False)
        if not daily.empty
        else []
    )
    longitudinal_frames: list[pd.DataFrame] = []
    regime_frames: list[pd.DataFrame] = []
    normalized_regime = _normalize_regime_daily(regime_daily)
    for strategy_id, version in strategy_keys:
        subset = daily[daily["strategy_id"].eq(strategy_id) & daily["strategy_version"].eq(version)]
        longitudinal_frames.append(longitudinal_board(subset, cadence="month", min_sessions=5))
        regime_frames.append(
            regime_review_board(subset, normalized_regime).assign(
                strategy_id=strategy_id, strategy_version=version
            )
        )
    longitudinal = _stamp_review(
        _concat_or_empty(longitudinal_frames), config, metrics_version=metrics_version
    )
    regime = _stamp_review(_concat_or_empty(regime_frames), config, metrics_version=metrics_version)
    longitudinal.to_csv(staging / "longitudinal_board.csv", index=False)
    regime.to_csv(staging / "regime_review_board.csv", index=False)

    overlap_rows: list[dict[str, object]] = []
    marginal_rows: list[dict[str, object]] = []
    daily_groups = (
        {
            (str(strategy_id), str(version)): group
            for (strategy_id, version), group in daily.groupby(
                ["strategy_id", "strategy_version"], dropna=False
            )
        }
        if not daily.empty
        else {}
    )
    holding_groups = (
        {
            (str(strategy_id), str(version)): group
            for (strategy_id, version), group in holdings.groupby(
                ["strategy_id", "strategy_version"], dropna=False
            )
        }
        if not holdings.empty
        else {}
    )
    keys = sorted(daily_groups)
    for index, left_key in enumerate(keys):
        for right_key in keys[index + 1 :]:
            pnl = pnl_overlap(daily_groups[left_key], daily_groups[right_key])
            overlap_rows.append(
                {
                    "left_strategy_id": left_key[0],
                    "left_strategy_version": left_key[1],
                    "right_strategy_id": right_key[0],
                    "right_strategy_version": right_key[1],
                    **pnl,
                    "etf_weight_overlap": weight_overlap(
                        holding_groups.get(left_key, pd.DataFrame()),
                        holding_groups.get(right_key, pd.DataFrame()),
                    ),
                }
            )
            if v2_rules:
                grid = combo_marginal_grid(
                    daily_groups[left_key],
                    daily_groups[right_key],
                    strategy_id=right_key[0],
                    strategy_version=right_key[1],
                )
                same_crash = pnl.get("same_crash_day_ratio", 0.0)
                grid["same_crash_day_ratio"] = (
                    float(same_crash) if isinstance(same_crash, (int, float)) else 0.0
                )
                grid["tracking_index_overlap"] = weight_overlap(
                    holding_groups.get(left_key, pd.DataFrame()),
                    holding_groups.get(right_key, pd.DataFrame()),
                    key="tracking_index_id",
                )
                grid["base_strategy_id"] = left_key[0]
                grid["candidate_strategy_id"] = right_key[0]
                marginal_rows.extend(grid.to_dict(orient="records"))
            else:
                marginal_rows.append(
                    {
                        "base_strategy_id": left_key[0],
                        "candidate_strategy_id": right_key[0],
                        **combo_marginal(daily_groups[left_key], daily_groups[right_key]),
                    }
                )
    overlap = _stamp_review(pd.DataFrame(overlap_rows), config, metrics_version=metrics_version)
    marginal = _stamp_review(pd.DataFrame(marginal_rows), config, metrics_version=metrics_version)
    overlap.to_csv(staging / "overlap_risk_board.csv", index=False)
    marginal.to_csv(staging / "combo_marginal_board.csv", index=False)

    # NAV/IOPV and index returns are optional datasets; absence is explicit evidence.
    prices_with_returns = prices.copy()
    if "return" not in prices_with_returns:
        prices_with_returns = prices_with_returns.sort_values(["security_code", "trade_date"])
        if "adj_factor" in prices_with_returns.columns:
            adj = pd.to_numeric(prices_with_returns["adj_factor"], errors="coerce").fillna(1.0)
            prices_with_returns["_eff_close"] = (
                pd.to_numeric(prices_with_returns["close"], errors="coerce") * adj
            )
            prices_with_returns["return"] = prices_with_returns.groupby("security_code")[
                "_eff_close"
            ].pct_change(fill_method=None)
            prices_with_returns = prices_with_returns.drop(columns=["_eff_close"])
        else:
            prices_with_returns["return"] = prices_with_returns.groupby("security_code")[
                "close"
            ].pct_change(fill_method=None)
    tracking_loader = getattr(provider, "tracking_benchmark_returns", None)
    tracking_benchmarks = (
        tracking_loader(config.start, config.end)
        if tracking_loader is not None
        else pd.DataFrame(columns=["trade_date", "benchmark_return"])
    )
    tracking_not_applicable = _tracking_not_applicable_codes(instruments)
    tracking = _stamp_review(
        tracking_error_board(
            prices_with_returns,
            tracking_benchmarks,
            not_applicable_codes=tracking_not_applicable,
        ),
        config,
        metrics_version=metrics_version,
    )
    premium_prices = _merge_nav_iopv(prices, nav_iopv)
    premium = _stamp_review(
        premium_discount_board(premium_prices), config, metrics_version=metrics_version
    )
    tracking.to_csv(staging / "tracking_error_board.csv", index=False)
    premium.to_csv(staging / "premium_discount_board.csv", index=False)
    episode_frames: list[pd.DataFrame] = []
    for strategy_id, version in strategy_keys:
        episode_frames.append(
            relative_value_episode_board(
                premium_prices,
                strategy_id=str(strategy_id),
                strategy_version=str(version),
            )
        )
    episodes = _stamp_review(
        _concat_or_empty(episode_frames), config, metrics_version=metrics_version
    )
    episodes.to_csv(staging / "relative_value_episode_board.csv", index=False)
    calendar_loader = getattr(provider, "underlying_calendar", None)
    underlying_calendar = (
        calendar_loader(config.start, config.end) if calendar_loader is not None else None
    )
    cross_border = _stamp_review(
        cross_border_stale_board(prices, instruments, underlying_calendar),
        config,
        metrics_version=metrics_version,
    )
    cross_border.to_csv(staging / "cross_border_stale_board.csv", index=False)
    quality_frames: list[pd.DataFrame] = []
    for strategy_id, version in strategy_keys:
        quality_frames.append(
            product_quality_board(
                instruments,
                tracking=tracking,
                premium=premium,
                stale=cross_border,
                strategy_id=str(strategy_id),
                strategy_version=str(version),
                selected_exposure=holdings.loc[
                    holdings["strategy_id"].astype(str).eq(str(strategy_id))
                    & holdings["strategy_version"].astype(str).eq(str(version))
                ]
                if not holdings.empty
                else pd.DataFrame(),
            )
        )
    quality = _stamp_review(
        _concat_or_empty(quality_frames), config, metrics_version=metrics_version
    )
    quality.to_csv(staging / "product_quality_board.csv", index=False)
    counterfactual_frames: list[pd.DataFrame] = []
    for strategy_id, version in strategy_keys:
        subset = daily[
            daily["strategy_id"].astype(str).eq(str(strategy_id))
            & daily["strategy_version"].astype(str).eq(str(version))
        ]
        intent_subset = pd.DataFrame()
        counterfactual_frames.append(
            gate_counterfactual_board(
                subset,
                intents=intent_subset,
                strategy_id=str(strategy_id),
                strategy_version=str(version),
            )
        )
    counterfactual = _stamp_review(
        _concat_or_empty(counterfactual_frames), config, metrics_version=metrics_version
    )
    counterfactual.to_csv(staging / "gate_counterfactual_board.csv", index=False)
    return {
        "longitudinal": longitudinal,
        "regime": regime,
        "overlap": overlap,
        "combo_marginal": marginal,
        "tracking_error": tracking,
        "premium_discount": premium,
        "relative_value_episode": episodes,
        "cross_border": cross_border,
        "product_quality": quality,
        "gate_counterfactual": counterfactual,
    }


def _concat_or_empty(frames: list[pd.DataFrame]) -> pd.DataFrame:
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _normalize_regime_daily(frame: pd.DataFrame | None) -> pd.DataFrame | None:
    """Normalize the catalog regime key without inventing review evidence."""
    if frame is None or frame.empty:
        return None
    if not {"trade_date", "regime_id"}.issubset(frame.columns):
        return None
    normalized = frame[["trade_date", "regime_id"]].copy()
    normalized["trade_date"] = pd.to_datetime(normalized["trade_date"], errors="coerce")
    normalized = normalized.rename(columns={"regime_id": "regime"})
    normalized = normalized.dropna(subset=["trade_date", "regime"])
    if normalized.empty or normalized["trade_date"].duplicated().any():
        return None
    return normalized


def _merge_nav_iopv(prices: pd.DataFrame, nav_iopv: pd.DataFrame | None) -> pd.DataFrame:
    """Attach frozen NAV/IOPV review fields without changing execution prices."""
    if nav_iopv is None or nav_iopv.empty:
        return prices
    required = {"trade_date", "security_code"}
    value_columns = [column for column in ("nav", "iopv") if column in nav_iopv.columns]
    if not required.issubset(nav_iopv.columns) or not value_columns:
        return prices
    values = nav_iopv[["trade_date", "security_code", *value_columns]].copy()
    values["trade_date"] = pd.to_datetime(values["trade_date"], errors="coerce")
    values["security_code"] = values["security_code"].astype(str)
    values = values.dropna(subset=["trade_date", "security_code"])
    if values.duplicated(["trade_date", "security_code"]).any():
        return prices
    base = prices.copy()
    base["trade_date"] = pd.to_datetime(base["trade_date"], errors="coerce")
    base["security_code"] = base["security_code"].astype(str)
    for column in value_columns:
        if column in base.columns:
            base = base.drop(columns=[column])
    return base.merge(
        values,
        on=["trade_date", "security_code"],
        how="left",
        validate="many_to_one",
    )


def _tracking_not_applicable_codes(instruments: pd.DataFrame) -> set[str]:
    """Return only explicitly declared non-index instruments."""
    required = {"security_code", "tracking_index_status"}
    if not required.issubset(instruments.columns):
        return set()
    codes = instruments.loc[
        instruments["tracking_index_status"].astype(str).eq("not_applicable"), "security_code"
    ]
    return {str(code) for code in codes}


def _load_trial_matrix(
    card: object, project_root: Path, bundle_root: Path | None
) -> pd.DataFrame | None:
    raw = getattr(card, "raw", {})
    evidence = raw.get("evidence", {}) if isinstance(raw, dict) else {}
    configured = evidence.get("trial_matrix_path") if isinstance(evidence, dict) else None
    if configured:
        path = Path(str(configured))
        path = path if path.is_absolute() else project_root / path
    elif bundle_root is not None:
        path = bundle_root / "evidence" / "trial_matrix.parquet"
    else:
        return None
    if path.exists():
        return pd.read_parquet(path)
    csv_path = path.with_suffix(".csv")
    return pd.read_csv(csv_path) if csv_path.exists() else None


def _stamp_review(
    frame: pd.DataFrame, config: AdmissionConfig, *, metrics_version: str = ""
) -> pd.DataFrame:
    stamped = frame.copy()
    stamped["run_id"] = config.run_id
    stamped["schema_version"] = "review_outputs/1.0"
    stamped["rule_version"] = config.decision_rule_set
    if metrics_version:
        stamped["metrics_version"] = metrics_version
    return stamped


def _profile_history_issues(
    requirements: dict[str, int], frames: dict[str, pd.DataFrame]
) -> list[str]:
    """Fail closed when a selected profile lacks its algorithmic warm-up."""
    issues: list[str] = []
    for dataset, minimum in requirements.items():
        frame = frames.get(dataset)
        if frame is None or frame.empty:
            continue
        if "trade_date" not in frame.columns:
            issues.append(f"{dataset}:profile_history_unverifiable")
            continue
        dates = pd.to_datetime(frame["trade_date"], errors="coerce")
        if "security_code" in frame.columns:
            counts = (
                frame.assign(_profile_trade_date=dates)
                .groupby("security_code")["_profile_trade_date"]
                .nunique()
            )
            if counts.empty or (counts < minimum).any():
                issues.append(f"{dataset}:profile_min_history_sessions:{minimum}")
        elif dates.nunique() < minimum:
            issues.append(f"{dataset}:profile_min_history_sessions:{minimum}")
    return issues


def _context(
    *,
    config: AdmissionConfig,
    as_of: pd.Timestamp,
    effective: pd.Timestamp,
    snapshot_id: str,
    known_cutoff: pd.Timestamp,
) -> DecisionContext:
    effective_at = _shanghai_timestamp(effective).replace(
        hour=9, minute=30, second=0, microsecond=0
    )
    return DecisionContext(
        run_id=config.run_id,
        as_of_date=as_of.date(),
        known_cutoff=known_cutoff.to_pydatetime(),
        decision_at=known_cutoff.to_pydatetime(),
        effective_from=effective_at.to_pydatetime(),
        mode=config.mode,
        data_snapshot_id=snapshot_id,
    )


def _synthesize_missing_corporate_actions_from_adj_factor(
    prices: pd.DataFrame | None,
    existing_ca: pd.DataFrame | None,
    *,
    price_basis: str | None = None,
) -> pd.DataFrame | None:
    """Synthesize missing split/dividend corporate actions from adj_factor jumps.

    Only runs when ``price_basis`` is ``None`` (direct callers) or ``raw_with_adj_factor``
    (never on ``qfq_legacy``), and only fills (security_code, ex_date) pairs absent from
    existing_ca so explicit corporate_actions.parquet entries are never double-counted.
    """
    if price_basis is not None and str(price_basis).strip().lower() != "raw_with_adj_factor":
        return existing_ca
    if prices is None or prices.empty or "adj_factor" not in prices.columns:
        return existing_ca
    if not {"security_code", "trade_date", "close"}.issubset(prices.columns):
        return existing_ca
    existing_keys: set[tuple[str, pd.Timestamp]] = set()
    if existing_ca is not None and not existing_ca.empty and "ex_date" in existing_ca.columns:
        code_col = "security_code" if "security_code" in existing_ca.columns else "code"
        if code_col in existing_ca.columns:
            ex_norm = pd.to_datetime(existing_ca["ex_date"], errors="coerce").dt.normalize()
            for c, d in zip(existing_ca[code_col].astype(str), ex_norm, strict=False):
                if pd.notna(d):
                    existing_keys.add((c, pd.Timestamp(d)))

    work = prices[["security_code", "trade_date", "close", "adj_factor"]].copy()
    work["trade_date"] = pd.to_datetime(work["trade_date"], errors="coerce").dt.normalize()
    work["close"] = pd.to_numeric(work["close"], errors="coerce")
    work["adj_factor"] = pd.to_numeric(work["adj_factor"], errors="coerce")
    work = work.dropna(subset=["security_code", "trade_date", "close", "adj_factor"])
    work = work.sort_values(["security_code", "trade_date"]).drop_duplicates(
        subset=["security_code", "trade_date"], keep="last"
    )
    work["prev_adj"] = work.groupby("security_code")["adj_factor"].shift(1)
    work["prev_close"] = work.groupby("security_code")["close"].shift(1)
    work["ratio"] = work["adj_factor"] / work["prev_adj"]
    jumps = work[
        work["prev_adj"].gt(0)
        & work["prev_close"].gt(0)
        & work["ratio"].notna()
        & (work["ratio"] - 1.0).abs().gt(1e-4)
    ]
    if jumps.empty:
        return existing_ca

    synth_rows: list[dict[str, object]] = []
    for row in jumps.itertuples(index=False):
        code = str(row.security_code)
        ex_dt = pd.Timestamp(row.trade_date)
        if (code, ex_dt) in existing_keys:
            continue
        ratio = float(row.ratio)
        prev_close = float(row.prev_close)
        if ratio >= 1.25 or ratio <= 0.80:
            synth_rows.append(
                {
                    "ex_date": ex_dt,
                    "security_code": code,
                    "action_type": "split" if ratio > 1.0 else "reverse_split",
                    "cash_per_share": 0.0,
                    "split_ratio": ratio,
                }
            )
        elif ratio > 1.0001:
            div_ps = prev_close * (1.0 - 1.0 / ratio)
            if div_ps > 0.0:
                synth_rows.append(
                    {
                        "ex_date": ex_dt,
                        "security_code": code,
                        "action_type": "cash_dividend",
                        "cash_per_share": div_ps,
                        "split_ratio": 1.0,
                    }
                )
        elif ratio < 0.9999:
            synth_rows.append(
                {
                    "ex_date": ex_dt,
                    "security_code": code,
                    "action_type": "reverse_split",
                    "cash_per_share": 0.0,
                    "split_ratio": ratio,
                }
            )

    if not synth_rows:
        return existing_ca
    synth_df = pd.DataFrame(synth_rows)
    if existing_ca is None or existing_ca.empty:
        return synth_df
    return pd.concat([existing_ca, synth_df], ignore_index=True)


synthesize_missing_corporate_actions_from_adj_factor = (
    _synthesize_missing_corporate_actions_from_adj_factor
)


def _historical_known_cutoffs(
    data_frames: dict[str, pd.DataFrame],
    calendar: pd.DatetimeIndex,
    *,
    timing_version: str,
) -> dict[pd.Timestamp, pd.Timestamp]:
    sessions = pd.DatetimeIndex(calendar).normalize()
    if timing_version == HISTORICAL_T_CLOSE_TIMING_VERSION:
        return {
            pd.Timestamp(session): _shanghai_timestamp(session).replace(
                hour=16, minute=0, second=0, microsecond=0
            )
            for session in sessions
        }
    if timing_version != BUNDLE_KNOWN_AT_TIMING_VERSION:
        raise ValueError(f"unsupported historical decision timing version: {timing_version}")
    cutoffs: dict[pd.Timestamp, pd.Timestamp] = {}
    for frame in data_frames.values():
        if not {"trade_date", "known_at"}.issubset(frame.columns):
            continue
        dates = pd.to_datetime(frame["trade_date"], errors="coerce")
        if dates.isna().any():
            raise ValueError("historical data contains invalid trade_date")
        if dates.dt.tz is not None:
            dates = dates.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
        known_at = pd.to_datetime(frame["known_at"], errors="coerce")
        if known_at.isna().any():
            raise ValueError("historical data contains invalid known_at")
        if known_at.dt.tz is None:
            known_at = known_at.dt.tz_localize("Asia/Shanghai")
        else:
            known_at = known_at.dt.tz_convert("Asia/Shanghai")
        known_by_session = (
            pd.DataFrame({"trade_date": dates.dt.normalize(), "known_at": known_at})
            .groupby("trade_date", sort=False)["known_at"]
            .max()
        )
        for session, cutoff in known_by_session.items():
            timestamp = pd.Timestamp(cutoff)
            existing = cutoffs.get(pd.Timestamp(session))
            if existing is None or timestamp > existing:
                cutoffs[pd.Timestamp(session)] = timestamp
    missing = [session.date().isoformat() for session in sessions[:-1] if session not in cutoffs]
    if missing:
        raise ValueError(
            "bundle_known_at/v1 requires explicit known_at for every decision session: "
            + ", ".join(missing[:5])
        )
    return cutoffs


def _shanghai_timestamp(value: object) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    return (
        timestamp.tz_localize("Asia/Shanghai")
        if timestamp.tzinfo is None
        else timestamp.tz_convert("Asia/Shanghai")
    )


def _write_scenario_outputs(directory: Path, result: _ScenarioResult) -> None:
    result.intents.to_parquet(directory / "target_portfolio_intent.parquet", index=False)
    result.snapshots.to_csv(directory / "intent_snapshots.csv", index=False)
    result.rejected.to_parquet(directory / "intent_rejections.parquet", index=False)
    result.execution.to_parquet(directory / "execution_board.parquet", index=False)
    result.execution.to_parquet(directory / "order_ledger.parquet", index=False)
    trades = (
        result.execution[result.execution["execution_status"].isin(["FILLED", "PARTIAL"])]
        if "execution_status" in result.execution
        else result.execution.copy()
    )
    trades.to_parquet(directory / "trade_ledger.parquet", index=False)
    result.holdings.to_parquet(directory / "holdings.parquet", index=False)
    result.cash.to_parquet(directory / "cash_ledger.parquet", index=False)
    result.rebalance.to_parquet(directory / "rebalance_ledger.parquet", index=False)
    result.daily.to_parquet(directory / "daily_portfolio_pnl.parquet", index=False)


def _write_primary_outputs(directory: Path, result: _ScenarioResult) -> None:
    _write_scenario_outputs(directory, result)
    if not result.daily.empty:
        start = str(pd.to_datetime(result.daily["trade_date"]).min().date())
        end = str(pd.to_datetime(result.daily["trade_date"]).max().date())
        period_board(result.daily, {"research": (start, end)}).to_csv(
            directory / "period_board.csv", index=False
        )
    yearly_board(result.daily).to_csv(directory / "yearly_board.csv", index=False)
    etf_exposure_board(result.holdings).to_csv(directory / "etf_exposure_board.csv", index=False)


def _write_report(path: Path, decisions: list[dict[str, Any]], config: AdmissionConfig) -> None:
    lines = [
        f"# ETF Admission Run `{config.run_id}`",
        "",
        f"- Mode: `{config.mode}`",
        f"- Primary scenario: `{config.primary_scenario}`",
        f"- Scenarios: `{', '.join(item.scenario_id for item in config.scenarios)}`",
        "",
        "## Decisions",
        "",
        "| Strategy | Version | Engineering | Decision | Reason |",
        "|---|---|---|---|---|",
    ]
    for decision in decisions:
        lines.append(
            "| {strategy_id} | {strategy_version} | {engineering_status} | "
            "{admission_decision} | {review_note} |".format(
                **{**decision, "review_note": decision.get("review_note", "")}
            )
        )
    lines.extend(
        [
            "",
            "This report is generated from the immutable run artifacts. "
            "It is not a production approval record.",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _dependency_version(project_root: Path) -> str:
    """Render the locked upstream identity into every decision row."""
    path = project_root / "dependency" / "analysis_v2.lock.yaml"
    if not path.exists():
        return "analysis_v2_unverified"
    lock = load_lock(path)
    if lock.is_pending:
        return "analysis_v2_unverified"
    suffix = f"@{lock.source_commit}" if lock.source_commit else ""
    return f"{lock.package}=={lock.version}{suffix}"


def _validate_base_portfolio(
    base: dict[str, str] | None,
    *,
    project_root: Path,
) -> tuple[str, str]:
    """Validate the immutable Diversifier reference without loading PnL here."""
    required = {
        "context_id",
        "source_run_id",
        "manifest_sha256",
        "daily_pnl_artifact",
        "holdings_artifact",
    }
    if not base:
        return "BLOCKED", "DIVERSIFIER_BASE_PORTFOLIO_REQUIRED"
    missing = sorted(required - set(base))
    if missing:
        return "BLOCKED", f"DIVERSIFIER_BASE_PORTFOLIO_FIELDS_MISSING:{','.join(missing)}"
    for key in ("daily_pnl_artifact", "holdings_artifact"):
        path = Path(base[key])
        if not path.is_absolute():
            path = project_root / path
        if not path.exists():
            return "BLOCKED", f"DIVERSIFIER_BASE_ARTIFACT_MISSING:{key}"
    manifest_artifact = base.get("manifest_artifact")
    if manifest_artifact:
        manifest_path = Path(manifest_artifact)
        if not manifest_path.is_absolute():
            manifest_path = project_root / manifest_path
        if not manifest_path.exists():
            return "BLOCKED", "DIVERSIFIER_BASE_MANIFEST_MISSING"
        if sha256_file(manifest_path) != base["manifest_sha256"]:
            return "BLOCKED", "DIVERSIFIER_BASE_MANIFEST_HASH_MISMATCH"
    return "PASS", ""


def _validate_card_evidence(card: object, *, project_root: Path, bundle_root: Path | None) -> None:
    raw = getattr(card, "raw", {})
    evidence = raw.get("evidence", {}) if isinstance(raw, dict) else {}
    if not isinstance(evidence, dict) or evidence.get("equivalence_status") != "verified":
        return
    configured = str(evidence.get("equivalence_report_path", ""))
    report_path = Path(configured)
    if not report_path.is_absolute():
        report_path = (
            (bundle_root / report_path) if bundle_root is not None else project_root / report_path
        )
    verify_equivalence_claim(
        report_path,
        strategy_id=str(raw.get("strategy_id", "")),
        strategy_version=str(raw.get("version", "")),
        source_evidence_id=str(evidence.get("source_evidence_id", "")),
    )
