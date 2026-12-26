"""Top-level admission run evaluator orchestrating scenarios and artifacts."""

from __future__ import annotations

import shutil
from dataclasses import asdict
from pathlib import Path

import pandas as pd

from ...artifacts import (
    artifact_hashes,
    base_manifest,
    prepare_run,
    publish_run,
    sha256_file,
    sha256_json,
    write_json,
)
from ...cards import load_card
from ...config import AdmissionConfig
from ...core.parsing import normalize_trade_date
from ...data.catalog import DataCatalog, DatasetSpec, load_dataset_specs
from ...data.contracts import (
    ETFDataProvider,
    upgrade_instrument_master,
    validate_instrument_master,
    validate_price_panel,
)
from ...data.requirements import load_data_requirements
from ...decision import build_decision_table
from ...dependency.equivalence import verify_equivalence_claim
from ...dependency.lock import load_lock
from ...evaluation import build_evaluation_freeze
from ...profiles import load_profile
from ...registry import StrategyRegistry
from ...review import (
    capacity_board,
    etf_exposure_board,
    execution_board,
    gate_review_board,
    period_board,
    single_strategy_board,
    trial_census_board,
    yearly_board,
)
from ...rules import compile_evaluation_rule_board, is_v2_or_newer_rules, load_rules
from ...runtime_spec import build_runtime_spec
from ...taxonomy import classify_card, contract_to_row
from .report_writer import (
    _load_trial_matrix,
    _stamp_review,
    _write_portfolio_review_outputs,
    _write_primary_outputs,
    _write_report,
    _write_scenario_outputs,
)
from .scenario import _load_benchmark_returns, _run_strategy_scenario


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
        if is_v2_or_newer_rules(config.decision_rule_set):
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
            if is_v2_or_newer_rules(config.decision_rule_set)
            else None
        )
        if rules is not None:
            instruments = upgrade_instrument_master(instruments)
            data_frames["etf_instrument_master"] = instruments
        prices = data_frames["etf_market_daily"]
        validate_instrument_master(instruments, version="2.0" if rules is not None else "1.0")
        validate_price_panel(prices)
        prices = prices.copy()
        prices["trade_date"] = normalize_trade_date(prices["trade_date"])
        data_frames["etf_market_daily"] = prices
        snapshot = catalog.freeze(config.start, config.end, frames=data_frames)
        write_json(staging / "data_snapshot.json", asdict(snapshot))
        write_json(staging / "config_snapshot.json", asdict(config))
        if rules is not None:
            write_json(staging / "ruleset_snapshot.json", rules.payload())

        calendar = pd.DatetimeIndex(sorted(normalize_trade_date(prices["trade_date"]).unique()))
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
        dates = normalize_trade_date(frame["trade_date"])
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
