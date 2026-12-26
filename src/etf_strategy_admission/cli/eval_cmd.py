"""L1 admission, evaluation, and periodic review CLI subcommands."""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from ..core.io import atomic_write_csv, load_strict_json
from ..data.contracts import ETFDataProvider
from ..registry import StrategyRegistry
from .common import cli_attr, emit_json, emit_text, logger


def register_parsers(sub: Any) -> None:
    validate = sub.add_parser("validate-card")
    validate.add_argument("path", type=Path)

    evaluate = sub.add_parser("evaluate")
    evaluate.add_argument("--config", type=Path, required=True)
    evaluate.add_argument(
        "--run-id",
        default=None,
        help="explicit immutable run id override; never overwrites an existing run",
    )
    evaluate.add_argument("--project-root", type=Path, default=None)
    evaluate.add_argument(
        "--fixture", action="store_true", help="use the deterministic fixture provider"
    )
    evaluate.add_argument(
        "--parquet-root",
        type=Path,
        default=None,
        help="use an externally prepared ETF parquet bundle",
    )
    evaluate.add_argument(
        "--require-bundle-manifest",
        action="store_true",
        help="require and verify bundle_manifest.yaml for --parquet-root",
    )
    evaluate.add_argument(
        "--analysis-v2", action="store_true", help="use the locked analysis_v2 ETF provider"
    )
    evaluate.add_argument(
        "--analysis-v2-lock", type=Path, default=Path("dependency/analysis_v2.lock.yaml")
    )
    evaluate.add_argument(
        "--registry-lock",
        type=Path,
        default=Path("dependency/strategy_registry.lock.yaml"),
        help="immutable strategy bundle lock required for external providers",
    )
    evaluate.add_argument(
        "--installed-registry",
        action="store_true",
        help="resolve strategy entry points from installed bundle wheels",
    )

    periodic = sub.add_parser("periodic-review")
    periodic.add_argument("--pnl", type=Path, required=True)
    periodic.add_argument("--strategy-id", required=True)
    periodic.add_argument("--version", required=True)
    periodic.add_argument("--previous-status", default="paper")
    periodic.add_argument("--min-sessions", type=int, default=20)
    periodic.add_argument("--output", type=Path, default=None)
    periodic.add_argument("--output-root", type=Path, default=None)
    periodic.add_argument("--run-id", default=None)
    periodic.add_argument("--cadence", choices=("day", "week", "month", "quarter"), default="month")

    freeze = sub.add_parser("evaluation-freeze")
    freeze.add_argument("--output-root", type=Path, required=True)
    freeze.add_argument("--run-id", required=True)
    freeze.add_argument("--strategy-id", required=True)
    freeze.add_argument("--strategy-version", required=True)
    freeze.add_argument("--card-sha256", required=True)
    freeze.add_argument("--profile-sha256", default="")
    freeze.add_argument("--rule-set-id", default="etf_decision_rules/2.0")
    freeze.add_argument("--rule-set-sha256", required=True)
    freeze.add_argument("--metrics-version", default="etf_metrics/2.0")
    freeze.add_argument("--period-spec", type=Path, required=True)
    freeze.add_argument("--dependency-lock-sha256", required=True)
    freeze.add_argument("--data-snapshot-sha256", required=True)

    trial = sub.add_parser("trial-census")
    trial.add_argument("--input", type=Path, required=True)
    trial.add_argument("--output-root", type=Path, required=True)
    trial.add_argument("--run-id", required=True)
    trial.add_argument("--strategy-id", required=True)
    trial.add_argument("--version", required=True)
    trial.add_argument("--source-evidence-id", required=True)
    trial.add_argument("--observed-sharpe", type=float, default=None)

    activate = sub.add_parser("activation-plan")
    activate.add_argument("--strategy-id", required=True)
    activate.add_argument("--version", required=True)
    activate.add_argument("--lifecycle-status", required=True)
    activate.add_argument("--allocation", type=float, required=True)
    activate.add_argument("--decision", required=True)
    activate.add_argument("--health-status", default="PASS")
    activate.add_argument("--recommended-max-allocation", type=float, default=None)
    activate.add_argument("--root", type=Path, default=None)


def handle_validate_card(args: argparse.Namespace) -> int:
    from ..cards import load_card

    card = load_card(args.path)
    logger.debug("Validated card %s/%s (%s)", card.strategy_id, card.version, card.sha256)
    emit_text(f"OK {card.strategy_id}/{card.version} {card.sha256}")
    return 0


def handle_periodic_review(args: argparse.Namespace) -> int:
    daily = cli_attr("_read_frame")(args.pnl)
    if args.output_root is not None:
        if not args.run_id:
            raise SystemExit("--run-id is required with --output-root")
        run_path = cli_attr("run_periodic_review")(
            daily,
            output_root=args.output_root,
            run_id=args.run_id,
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            previous_status=args.previous_status,
            cadence=args.cadence,
            min_sessions=args.min_sessions,
        )
        emit_text(run_path)
        result_path = run_path / "result.json"
        if result_path.is_file():
            result_payload = load_strict_json(result_path)
            if result_payload.get("recommendation") in {"Kill", "Degrade"}:
                return 1
        return 0
    periodic_result = cli_attr("review_strategy_periodically")(
        daily,
        strategy_id=args.strategy_id,
        strategy_version=args.version,
        previous_status=args.previous_status,
        min_sessions=args.min_sessions,
    )
    if args.output is not None:
        atomic_write_csv(args.output, periodic_result.board, index=False)
    emit_text(periodic_result.board.to_json(orient="records"))
    return 0 if periodic_result.recommendation not in {"Kill", "Degrade"} else 1


def handle_evaluation_freeze(args: argparse.Namespace) -> int:
    period_spec = yaml.safe_load(args.period_spec.read_text(encoding="utf-8"))
    if not isinstance(period_spec, dict):
        raise ValueError("period_spec must be a mapping")
    evaluation_record = cli_attr("build_evaluation_freeze")(
        run_id=args.run_id,
        strategy_id=args.strategy_id,
        strategy_version=args.strategy_version,
        card_sha256=args.card_sha256,
        profile_sha256=args.profile_sha256,
        rule_set_id=args.rule_set_id,
        rule_set_sha256=args.rule_set_sha256,
        metrics_version=args.metrics_version,
        period_spec=period_spec,
        dependency_lock_sha256=args.dependency_lock_sha256,
        data_snapshot_sha256=args.data_snapshot_sha256,
    )
    emit_text(cli_attr("persist_evaluation_freeze")(evaluation_record, args.output_root))
    return 0


def handle_trial_census(args: argparse.Namespace) -> int:
    path = cli_attr("build_trial_census_artifact")(
        cli_attr("_read_frame")(args.input),
        output_root=args.output_root,
        run_id=args.run_id,
        strategy_id=args.strategy_id,
        strategy_version=args.version,
        source_evidence_id=args.source_evidence_id,
        observed_sharpe=args.observed_sharpe,
    )
    emit_text(path)
    return 0


def handle_activation_plan(args: argparse.Namespace) -> int:
    plan = cli_attr("build_activation_plan")(
        strategy_id=args.strategy_id,
        strategy_version=args.version,
        lifecycle_status=args.lifecycle_status,
        desired_allocation=args.allocation,
        decision=args.decision,
        health_status=args.health_status,
        recommended_max_allocation=args.recommended_max_allocation,
    )
    if args.root is not None:
        emit_text(cli_attr("persist_activation_plan")(plan, args.root))
    else:
        emit_json(plan.__dict__, indent=2, sort_keys=True)
    return 0


def handle_evaluate(args: argparse.Namespace) -> int:
    selected_sources = sum(
        [bool(args.fixture), args.parquet_root is not None, bool(args.analysis_v2)]
    )
    if selected_sources > 1:
        raise SystemExit("--fixture, --parquet-root, and --analysis-v2 are mutually exclusive")
    project_root = args.project_root or Path.cwd()
    config = cli_attr("load_config")(args.config)
    if args.run_id:
        config = replace(config, run_id=str(args.run_id))
    provider: ETFDataProvider
    registry: StrategyRegistry
    if args.fixture:
        provider = cli_attr("fixture_provider")()
        registry = (
            cli_attr("discover_installed_strategy_registry")(provider.instrument_master())
            if args.installed_registry
            else cli_attr("fixture_registry")(project_root)
        )
    elif args.parquet_root is not None:
        provider = cli_attr("ParquetETFProvider")(
            args.parquet_root,
            require_manifest=args.require_bundle_manifest or config.require_bundle_manifest,
        )
        registry = (
            cli_attr("discover_installed_strategy_registry")(provider.instrument_master())
            if args.installed_registry
            else cli_attr("discover_strategy_registry")(
                project_root, provider.instrument_master()
            )
        )
    elif args.analysis_v2:
        receipt = cli_attr("verify_installed_release")(cli_attr("load_lock")(args.analysis_v2_lock))
        if receipt["status"] != "PASS":
            raise SystemExit(json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False))
        provider = cli_attr("AnalysisV2ETFProvider").from_public_api()
        registry = (
            cli_attr("discover_installed_strategy_registry")(provider.instrument_master())
            if args.installed_registry
            else cli_attr("discover_strategy_registry")(
                project_root, provider.instrument_master()
            )
        )
    else:
        raise SystemExit("choose one of --fixture, --parquet-root or --analysis-v2")
    if not args.fixture:
        registry_receipt = cli_attr("verify_registry_lock")(
            args.registry_lock,
            registry,
            project_root=project_root,
        )
        if registry_receipt["status"] != "PASS":
            raise SystemExit(
                json.dumps(registry_receipt, indent=2, sort_keys=True, allow_nan=False)
            )
    run_path = cli_attr("evaluate_config")(
        config,
        project_root=project_root,
        provider=provider,
        registry=registry,
    )
    logger.debug("Completed evaluation run: %s", run_path)
    emit_text(run_path)
    return 0


HANDLERS = {
    "validate-card": handle_validate_card,
    "evaluate": handle_evaluate,
    "evaluation-freeze": handle_evaluation_freeze,
    "periodic-review": handle_periodic_review,
    "trial-census": handle_trial_census,
    "activation-plan": handle_activation_plan,
}
