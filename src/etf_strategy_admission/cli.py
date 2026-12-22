"""Command line interface."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .admission.cli_handlers import handle_admission_command, register_admission_subparsers
from .artifacts import sha256_json
from .automated_governance import (
    build_ai_audit,
    build_automated_eligibility,
    build_automated_freeze,
    build_data_technical_policy,
    build_equivalence_audit,
    build_technical_evidence_set,
    load_technical_evidence_set,
    persist_ai_audit,
    persist_automated_eligibility,
    persist_automated_freeze,
    persist_data_technical_policy,
    persist_equivalence_audit,
)
from .config import load_config, normalize_daily_config_paths
from .daily_paper import load_daily_config, run_daily_paper
from .daily_report import render_daily_report
from .data.analysis_v2_provider import AnalysisV2ETFProvider
from .data.bundle import verify_bundle_manifest, write_bundle_manifest
from .data.contracts import ETFDataProvider
from .data.export import export_bundle
from .data.governance import build_data_governance_signoff, persist_data_governance_signoff
from .data.parquet_provider import ParquetETFProvider
from .data.source_adapters import load_source_config
from .dependency.equivalence import compare_signal_frames, write_equivalence_report
from .dependency.lock import load_lock, verify_installed_release, write_wheel_lock
from .dependency.registry_lock import verify_registry_lock, write_registry_lock
from .dependency.source_evidence import verify_source_evidence
from .dependency.wheel_lock import verify_wheel_lock
from .dependency.wheel_lock import write_wheel_lock as write_strategy_wheel_lock
from .evaluation import build_evaluation_freeze, persist_evaluation_freeze
from .forward import (
    ForwardStateCorruptionError,
    load_forward_daily_pnl,
    rebuild_forward_state,
)
from .governance import (
    build_data_governance_policy,
    build_equivalence_approval,
    build_forward_eligibility,
    build_strategy_freeze,
    persist_data_governance_policy,
    persist_data_policy_receipt,
    persist_equivalence_approval,
    persist_forward_eligibility,
    persist_strategy_freeze,
    verify_data_policy,
)
from .lifecycle import (
    build_activation_plan,
    create_approval,
    persist_activation_plan,
    persist_approval,
)
from .lockbox import build_lockbox_from_run, persist_lockbox
from .paper_book import replay_paper_book, settle_t1_session, write_t_session
from .periodic import review_forward_periodically, review_strategy_periodically, run_periodic_review
from .registry import (
    StrategyRegistry,
    discover_installed_strategy_registry,
    discover_strategy_registry,
)
from .runner import evaluate_config
from .runner_support import fixture_provider, fixture_registry
from .trial_artifacts import build_trial_census_artifact


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="etf-admission")
    sub = parser.add_subparsers(dest="command", required=True)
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
    paper = sub.add_parser("paper-session")
    paper.add_argument("--book-root", type=Path, required=True)
    paper.add_argument("--trade-date", required=True)
    paper.add_argument("--strategy-id", required=True)
    paper.add_argument("--version", required=True)
    paper.add_argument("--intent", type=Path, required=True)
    paper.add_argument("--planned-orders", type=Path, required=True)
    paper.add_argument("--config-sha256", required=True)
    settle = sub.add_parser("paper-settle")
    settle.add_argument("--book-root", type=Path, required=True)
    settle.add_argument("--trade-date", required=True)
    settle.add_argument("--strategy-id", required=True)
    settle.add_argument("--execution", type=Path, required=True)
    settle.add_argument("--holdings", type=Path, required=True)
    settle.add_argument("--daily-pnl", type=Path, required=True)
    settle.add_argument("--execution-sha256", default=None)
    replay = sub.add_parser("paper-replay")
    replay.add_argument("--book-root", type=Path, required=True)
    approve = sub.add_parser(
        "lifecycle-approve", help="legacy human lifecycle approval; not personal mode"
    )
    approve.add_argument("--root", type=Path, required=True)
    approve.add_argument("--strategy-id", required=True)
    approve.add_argument("--version", required=True)
    approve.add_argument("--from-status", required=True)
    approve.add_argument("--to-status", required=True)
    approve.add_argument("--decision-run-id", required=True)
    approve.add_argument("--decision-sha256", required=True)
    approve.add_argument("--approver", required=True)
    approve.add_argument("--reason", required=True)
    approve.add_argument("--effective-from", required=True)
    lockbox = sub.add_parser(
        "lockbox-approve", help="legacy lockbox approval compatibility; not personal mode"
    )
    lockbox.add_argument("--root", type=Path, required=True)
    lockbox.add_argument("--run-root", type=Path, required=True)
    lockbox.add_argument("--strategy-id", required=True)
    lockbox.add_argument("--version", required=True)
    lockbox.add_argument("--approver", required=True)
    lockbox.add_argument("--reason", required=True)
    lockbox.add_argument("--lockbox-end", default=None)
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
    governance = sub.add_parser(
        "data-governance-signoff", help="legacy human signoff compatibility; not personal mode"
    )
    governance.add_argument("--bundle-root", type=Path, required=True)
    governance.add_argument("--root", type=Path, required=True)
    governance.add_argument("--data-approver", required=True)
    governance.add_argument("--quality-approver", required=True)
    governance.add_argument("--authorization-reference", required=True)
    governance.add_argument("--pit-statement", required=True)
    governance.add_argument("--purpose", required=True)
    governance.add_argument("--effective-at", required=True)
    governance.add_argument("--manifest", type=Path, default=None)
    activate = sub.add_parser("activation-plan")
    activate.add_argument("--strategy-id", required=True)
    activate.add_argument("--version", required=True)
    activate.add_argument("--lifecycle-status", required=True)
    activate.add_argument("--allocation", type=float, required=True)
    activate.add_argument("--decision", required=True)
    activate.add_argument("--health-status", default="PASS")
    activate.add_argument("--recommended-max-allocation", type=float, default=None)
    activate.add_argument("--root", type=Path, default=None)
    dependency = sub.add_parser("dependency-verify")
    dependency.add_argument("--lock", type=Path, required=True)
    dependency.add_argument("--artifact", type=Path, default=None)
    lock = sub.add_parser("dependency-lock")
    lock.add_argument("--artifact", type=Path, required=True)
    lock.add_argument("--output", type=Path, required=True)
    lock.add_argument("--package", default="analysis_v2")
    lock.add_argument("--api-contract", default="analysis_v2_public_api/1.0")
    lock.add_argument("--source-commit", default="")
    register_admission_subparsers(sub)
    registry_lock = sub.add_parser("registry-lock")
    registry_lock.add_argument("--project-root", type=Path, default=Path.cwd())
    registry_lock.add_argument("--output", type=Path, required=True)
    registry_lock.add_argument("--parquet-root", type=Path, default=None)
    registry_lock.add_argument("--include-fixtures", action="store_true")
    registry_lock.add_argument("--installed", action="store_true")
    registry_lock.add_argument("--require-passport", action="store_true")
    registry_lock.add_argument("--passports-dir", type=Path, default=None)
    registry_verify = sub.add_parser("registry-verify")
    registry_verify.add_argument("--project-root", type=Path, default=Path.cwd())
    registry_verify.add_argument("--lock", type=Path, required=True)
    registry_verify.add_argument("--parquet-root", type=Path, default=None)
    registry_verify.add_argument("--include-fixtures", action="store_true")
    registry_verify.add_argument("--installed", action="store_true")
    registry_verify.add_argument("--require-passport", action="store_true")
    registry_verify.add_argument(
        "--no-verify-weights", dest="verify_weights", action="store_false", default=True
    )
    evidence = sub.add_parser("evidence-verify")
    evidence.add_argument("--manifest", type=Path, required=True)
    evidence.add_argument("--source-root", type=Path, required=True)
    evidence.add_argument("--strategy-id", default=None)
    equivalence = sub.add_parser("equivalence-verify")
    equivalence.add_argument("--expected", type=Path, required=True)
    equivalence.add_argument("--actual", type=Path, required=True)
    equivalence.add_argument("--output", type=Path, required=True)
    equivalence.add_argument("--strategy-id", required=True)
    equivalence.add_argument("--strategy-version", default="v1")
    equivalence.add_argument("--source-evidence-id", required=True)
    equivalence.add_argument("--min-precision", type=float, default=0.99)
    equivalence.add_argument("--min-recall", type=float, default=0.99)
    equivalence.add_argument("--max-weight-mae", type=float, default=1e-8)
    equivalence_approve = sub.add_parser(
        "equivalence-approve", help="legacy human approval compatibility; not personal mode"
    )
    equivalence_approve.add_argument("--candidate-report", type=Path, required=True)
    equivalence_approve.add_argument("--output-root", type=Path, required=True)
    equivalence_approve.add_argument("--strategy-id", required=True)
    equivalence_approve.add_argument("--strategy-version", required=True)
    equivalence_approve.add_argument("--source-evidence-id", required=True)
    equivalence_approve.add_argument("--reviewer", required=True)
    equivalence_approve.add_argument("--reviewed-at", required=True)
    equivalence_approve.add_argument("--notes", default="")
    for name in ("timing", "source-independence", "universe", "ranking", "weighting"):
        equivalence_approve.add_argument(f"--{name}-checked", action="store_true")
    equivalence_approve.add_argument("--decision", choices=("verified", "rejected"), required=True)
    policy = sub.add_parser(
        "data-governance-policy-approve",
        help="legacy human policy approval compatibility; not personal mode",
    )
    policy.add_argument("--output-root", type=Path, required=True)
    policy.add_argument("--provider", required=True)
    policy.add_argument("--source-version", required=True)
    policy.add_argument("--exporter-release", required=True)
    policy.add_argument("--exporter-sha256", required=True)
    policy.add_argument("--dataset-schema", action="append", default=[], metavar="NAME=VERSION")
    policy.add_argument("--timezone", default="Asia/Shanghai")
    policy.add_argument("--adjustment-policy", required=True)
    policy.add_argument("--known-at-policy", required=True)
    policy.add_argument("--pit-policy", required=True)
    policy.add_argument("--purpose", required=True)
    policy.add_argument("--authorization-reference", required=True)
    policy.add_argument("--data-approver", required=True)
    policy.add_argument("--quality-approver", required=True)
    policy.add_argument("--effective-from", required=True)
    policy.add_argument("--expires-at", required=True)
    policy_verify = sub.add_parser("data-bundle-policy-verify")
    policy_verify.add_argument("--policy", type=Path, required=True)
    policy_verify.add_argument("--bundle-root", type=Path, required=True)
    policy_verify.add_argument("--manifest", type=Path, default=None)
    freeze = sub.add_parser(
        "strategy-freeze", help="legacy human freeze compatibility; not personal mode"
    )
    freeze.add_argument("--output-root", type=Path, required=True)
    freeze.add_argument("--strategy-id", required=True)
    freeze.add_argument("--strategy-version", required=True)
    freeze.add_argument("--card-sha256", required=True)
    freeze.add_argument("--profile-sha256", required=True)
    freeze.add_argument("--data-requirements-sha256", required=True)
    freeze.add_argument("--strategy-artifact-sha256", required=True)
    freeze.add_argument("--analysis-v2-artifact-sha256", required=True)
    freeze.add_argument("--equivalence-approval", type=Path, required=True)
    freeze.add_argument("--trial-census", type=Path, required=True)
    freeze.add_argument("--data-policy", type=Path, required=True)
    freeze.add_argument("--baseline-run", type=Path, required=True)
    freeze.add_argument("--observed-through", required=True)
    freeze.add_argument("--forward-start-after", required=True)
    freeze.add_argument("--execution-policy-id", default="etf_execution_policy")
    freeze.add_argument("--execution-policy-version", default="2.0")
    freeze.add_argument("--approver", required=True)
    freeze.add_argument("--reason", required=True)
    eligibility = sub.add_parser(
        "forward-eligibility-verify",
        help="legacy human eligibility compatibility; not personal mode",
    )
    eligibility.add_argument("--output-root", type=Path, required=True)
    eligibility.add_argument("--freeze", type=Path, required=True)
    eligibility.add_argument("--data-policy", type=Path, required=True)
    eligibility.add_argument("--equivalence-approval", type=Path, required=True)
    eligibility.add_argument("--trial-census", type=Path, required=True)
    eligibility.add_argument("--strategy-id", required=True)
    eligibility.add_argument("--strategy-version", required=True)
    eligibility.add_argument("--lifecycle-status", required=True)
    eligibility.add_argument("--valid-from", required=True)
    eligibility.add_argument("--valid-until", required=True)
    eligibility.add_argument(
        "--evidence-class", choices=("official", "engineering"), default="official"
    )
    prepare = sub.add_parser(
        "golden-forward-prepare",
        help="build fully automated personal-forward technical evidence",
    )
    prepare.add_argument("--bundle-root", type=Path, required=True)
    prepare.add_argument(
        "--source-config",
        type=Path,
        default=None,
        help="credential-free source adapter config bound into the technical policy",
    )
    prepare.add_argument("--candidate-report", type=Path, required=True)
    prepare.add_argument("--trial-census", type=Path, required=True)
    prepare.add_argument("--baseline-run", type=Path, required=True)
    prepare.add_argument("--release-manifest", type=Path, required=True)
    prepare.add_argument("--output-root", type=Path, required=True)
    prepare.add_argument("--project-root", type=Path, default=Path.cwd())
    prepare.add_argument("--strategy-id", default="etf_momentum_return")
    prepare.add_argument("--strategy-version", default="v2")
    prepare.add_argument("--profile-id", default="analysis_v2_v2")
    prepare.add_argument("--observed-through", default="2026-07-31")
    prepare.add_argument("--forward-start-after", default="2026-07-31")
    prepare.add_argument("--valid-from", default="2026-08-01T00:00:00+00:00")
    prepare.add_argument("--valid-until", default="2099-12-31T23:59:59+00:00")
    wheel_lock = sub.add_parser("strategy-wheel-lock")
    wheel_lock.add_argument("--wheel-dir", type=Path, required=True)
    wheel_lock.add_argument("--output", type=Path, required=True)
    wheel_verify = sub.add_parser("strategy-wheel-verify")
    wheel_verify.add_argument("--wheel-dir", type=Path, required=True)
    wheel_verify.add_argument("--lock", type=Path, required=True)
    bundle_lock = sub.add_parser("data-bundle-lock")
    bundle_lock.add_argument("--root", type=Path, required=True)
    bundle_lock.add_argument("--output", type=Path, default=None)
    bundle_lock.add_argument("--source-provider", default="external")
    bundle_lock.add_argument("--source-version", default="")
    bundle_lock.add_argument("--bundle-id", default=None)
    bundle_lock.add_argument("--exporter-release", default="")
    bundle_lock.add_argument("--exporter-sha256", default="")
    bundle_lock.add_argument("--dataset-schema", action="append", default=[])
    bundle_lock.add_argument("--adjustment-policy", default="")
    bundle_lock.add_argument("--known-at-policy", default="")
    bundle_lock.add_argument("--pit-policy", default="")
    bundle_verify = sub.add_parser("data-bundle-verify")
    bundle_verify.add_argument("--root", type=Path, required=True)
    bundle_verify.add_argument("--manifest", type=Path, default=None)
    source_verify = sub.add_parser(
        "data-source-verify",
        help="validate source adapter configuration without storing credentials",
    )
    source_verify.add_argument(
        "--config", type=Path, default=Path("config/data_sources.yaml")
    )
    bundle_export = sub.add_parser(
        "data-bundle-export",
        help="materialize an immutable ETF bundle from the locked analysis_v2 provider",
    )
    bundle_export.add_argument("--output-root", type=Path, required=True)
    bundle_export.add_argument("--start", required=True)
    bundle_export.add_argument("--end", required=True)
    bundle_export.add_argument("--dataset", action="append", default=[])
    bundle_export.add_argument("--benchmark-id", default=None)
    bundle_export.add_argument("--source-version", default="")
    bundle_export.add_argument(
        "--analysis-v2-lock", type=Path, default=Path("dependency/analysis_v2.lock.yaml")
    )
    daily = sub.add_parser("daily-paper-run")
    daily.add_argument("--config", type=Path, required=True)
    daily.add_argument("--target-date", default="auto")
    daily.add_argument("--state-dir", type=Path, default=None)
    daily.add_argument("--report-dir", type=Path, default=None)
    daily.add_argument("--project-root", type=Path, default=Path.cwd())
    daily.add_argument("--parquet-root", type=Path, default=None)
    daily.add_argument("--fixture", action="store_true")
    daily.add_argument("--installed-registry", action="store_true")
    daily.add_argument("--evidence-set", default="")
    daily.add_argument("--technical-evidence-set", type=Path, default=None)
    daily.add_argument("--portfolio-policy", type=Path, default=None)
    daily.add_argument("--forward-eligibility", type=Path, default=None)
    daily.add_argument("--data-policy", type=Path, default=None)
    daily.add_argument("--release-manifest", type=Path, default=None)
    daily.add_argument(
        "--strategy",
        action="append",
        default=None,
        help="limit execution to specific enabled strategy_id(s)",
    )
    forward_replay = sub.add_parser("forward-book-replay")
    forward_replay.add_argument("--book-root", type=Path, required=True)
    forward_replay.add_argument("--strategy-id", required=True)
    forward_replay.add_argument("--capital-base", type=float, default=1_000_000.0)
    forward_periodic = sub.add_parser("forward-periodic-review")
    pnl_source = forward_periodic.add_mutually_exclusive_group(required=True)
    pnl_source.add_argument("--pnl", type=Path)
    pnl_source.add_argument("--book-root", type=Path)
    forward_periodic.add_argument("--strategy-id", required=True)
    forward_periodic.add_argument("--version", required=True)
    forward_periodic.add_argument("--output-root", type=Path, required=True)
    forward_periodic.add_argument("--run-id", required=True)
    forward_periodic.add_argument("--min-sessions", type=int, default=20)
    forward_periodic.add_argument(
        "--job-root",
        type=Path,
        default=None,
        help="optional daily-paper job root; terminal data failures are included in review",
    )
    forward_periodic.add_argument("--technical-evidence-set", type=Path, default=None)
    forward_periodic.add_argument(
        "--book-type",
        choices=["strategy", "portfolio"],
        default="strategy",
    )
    portfolio_bt = sub.add_parser("portfolio-backtest")
    portfolio_bt.add_argument("--portfolio-policy", type=Path, required=True)
    portfolio_bt.add_argument("--parquet-root", type=Path, required=True)
    portfolio_bt.add_argument("--output-root", type=Path, required=True)
    portfolio_bt.add_argument("--run-id", required=True)
    portfolio_bt.add_argument("--start-date", default=None)
    portfolio_bt.add_argument("--end-date", default=None)
    portfolio_bt.add_argument("--initial-capital", type=float, default=1_000_000.0)
    portfolio_bt.add_argument("--project-root", type=Path, default=Path("."))
    portfolio_bt.add_argument("--installed-registry", action="store_true")
    portfolio_bt.add_argument("--require-bundle-manifest", action="store_true")
    daily_report_cmd = sub.add_parser("daily-paper-report")
    daily_report_cmd.add_argument("--job-manifest", type=Path, required=True)
    daily_report_cmd.add_argument("--report-dir", type=Path, required=True)
    return parser


def _automated_dependency_hashes(
    project_root: Path,
    *,
    strategy_id: str,
    strategy_version: str,
    profile_id: str,
) -> dict[str, str]:
    """Resolve all freeze hashes from the immutable project locks."""
    registry_path = project_root / "dependency" / "strategy_registry.lock.yaml"
    wheel_path = project_root / "dependency" / "strategy_wheels.lock.yaml"
    analysis_path = project_root / "dependency" / "analysis_v2.lock.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
    wheel_lock = yaml.safe_load(wheel_path.read_text(encoding="utf-8")) or {}
    analysis = yaml.safe_load(analysis_path.read_text(encoding="utf-8")) or {}
    entry = next(
        (
            item
            for item in registry.get("strategies", [])
            if str(item.get("strategy_id")) == strategy_id
            and str(item.get("version")) == strategy_version
        ),
        None,
    )
    if entry is None:
        raise ValueError(
            f"strategy is missing from registry lock: {strategy_id}/{strategy_version}"
        )
    profile_hash = str(entry.get("profile_sha256", {}).get(profile_id, ""))
    if not profile_hash:
        raise ValueError(f"profile is missing from registry lock: {strategy_id}/{profile_id}")
    wheel = next(
        (
            item
            for item in wheel_lock.get("wheels", [])
            if str(item.get("strategy_id")) == strategy_id
        ),
        None,
    )
    if wheel is None:
        raise ValueError(f"strategy wheel is missing from wheel lock: {strategy_id}")
    return {
        "card_sha256": str(entry.get("card_sha256", "")),
        "profile_sha256": profile_hash,
        "data_requirements_sha256": str(entry.get("data_requirements_sha256", "")),
        "strategy_artifact_sha256": str(wheel.get("sha256", "")),
        "analysis_v2_artifact_sha256": str(analysis.get("artifact_sha256", "")),
        "execution_policy_sha256": sha256_json(
            {
                "policy_id": "etf_execution_policy",
                "policy_version": "2.0",
                "execution_model": "next_open",
            }
        ),
    }


def _bind_calendar_overrides(project_root: Path | None) -> None:
    if os.environ.get("ETF_XSHG_CALENDAR_OVERRIDES"):
        return
    if project_root is None:
        return
    candidate = (
        Path(project_root).expanduser().resolve() / "config" / "xshg_calendar_overrides.yaml"
    )
    if candidate.is_file():
        os.environ["ETF_XSHG_CALENDAR_OVERRIDES"] = str(candidate)


_DAILY_BLOCKED_STATUSES = frozenset(
    {
        "FAILED",
        "DATA_BLOCKED",
        "BLOCKED_DATA",
        "BLOCKED_ACCOUNTING",
        "BLOCKED_SIGNAL",
        "BLOCKED_SUBSTRATEGY",
        "REJECTED",
        "REJECTED_RISK_LIMIT",
        "BLOCK",
    }
)


def _daily_paper_exit_code(daily_manifest: dict[str, Any]) -> int:
    status = str(daily_manifest.get("status", "")).upper()
    if status not in {"PASS", "NO_NEW_SESSION"}:
        return 1
    strategies = daily_manifest.get("strategies")
    if isinstance(strategies, list) and strategies:
        strat_statuses = [str(row.get("status", "")).upper() for row in strategies]
        if all(st in _DAILY_BLOCKED_STATUSES for st in strat_statuses):
            return 1
    portfolio = daily_manifest.get("portfolio")
    if isinstance(portfolio, dict) and portfolio:
        p_status = str(portfolio.get("status", "")).upper()
        if p_status in _DAILY_BLOCKED_STATUSES:
            return 1
    return 0


def _resolve_baseline_run(path: Path) -> Path:
    """Resolve --baseline-run whether given a manifest file or a run directory."""
    if path.is_file():
        return path
    if path.is_dir():
        for candidate_name in ("manifest.json", "run_manifest.json", "baseline.json"):
            candidate = path / candidate_name
            if candidate.is_file():
                return candidate
        raise FileNotFoundError(
            f"baseline run directory contains no manifest.json / run_manifest.json: {path}"
        )
    return path


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _bind_calendar_overrides(getattr(args, "project_root", None))
    if args.command == "validate-card":
        from .cards import load_card

        card = load_card(args.path)
        print(f"OK {card.strategy_id}/{card.version} {card.sha256}")
        return 0
    if args.command == "periodic-review":
        daily = _read_frame(args.pnl)
        if args.output_root is not None:
            if not args.run_id:
                raise SystemExit("--run-id is required with --output-root")
            run_path = run_periodic_review(
                daily,
                output_root=args.output_root,
                run_id=args.run_id,
                strategy_id=args.strategy_id,
                strategy_version=args.version,
                previous_status=args.previous_status,
                cadence=args.cadence,
                min_sessions=args.min_sessions,
            )
            print(run_path)
            result_path = run_path / "result.json"
            if result_path.is_file():
                result_payload = json.loads(result_path.read_text(encoding="utf-8"))
                if result_payload.get("recommendation") in {"Kill", "Degrade"}:
                    return 1
            return 0
        periodic_result = review_strategy_periodically(
            daily,
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            previous_status=args.previous_status,
            min_sessions=args.min_sessions,
        )
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            periodic_result.board.to_csv(args.output, index=False)
        print(periodic_result.board.to_json(orient="records"))
        return 0 if periodic_result.recommendation not in {"Kill", "Degrade"} else 1
    if args.command == "paper-session":
        session = write_t_session(
            args.book_root,
            trade_date=args.trade_date,
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            intent=_read_frame(args.intent),
            planned_orders=_read_frame(args.planned_orders),
            config_sha256=args.config_sha256,
        )
        print(session)
        return 0
    if args.command == "paper-settle":
        session = settle_t1_session(
            args.book_root,
            trade_date=args.trade_date,
            strategy_id=args.strategy_id,
            execution=_read_frame(args.execution),
            holdings=_read_frame(args.holdings),
            daily_pnl=_read_frame(args.daily_pnl),
            execution_sha256=args.execution_sha256,
        )
        print(session)
        return 0
    if args.command == "paper-replay":
        replay_receipt = replay_paper_book(args.book_root)
        print(json.dumps(replay_receipt, indent=2, sort_keys=True))
        return 0 if replay_receipt.get("status") == "PASS" else 1
    if args.command == "daily-paper-report":
        print(render_daily_report(args.job_manifest, args.report_dir))
        return 0
    if args.command == "data-source-verify":
        source_config = load_source_config(args.config)
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "schema_version": source_config["schema_version"],
                    "sources": [
                        {
                            "source_id": item["source_id"],
                            "adapter": item["adapter"],
                            "provider": item["provider"],
                            "endpoint": item["endpoint"],
                        }
                        for item in source_config["sources"]
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if args.command == "daily-paper-run":
        daily_config = normalize_daily_config_paths(load_daily_config(args.config), args.config)
        if args.evidence_set:
            daily_config = replace(daily_config, evidence_set_id=args.evidence_set)
        project_root = args.project_root.resolve()
        daily_provider: ETFDataProvider
        daily_registry: StrategyRegistry
        configured_bundle_root = daily_config.data_bundle_root
        if args.fixture:
            daily_provider = fixture_provider()
            daily_registry = fixture_registry(project_root)
        elif args.parquet_root is not None or configured_bundle_root is not None:
            bundle_root = args.parquet_root or configured_bundle_root
            if bundle_root is None:
                raise SystemExit("daily-paper-run data bundle resolution failed")
            daily_provider = ParquetETFProvider(bundle_root, require_manifest=True)
            if args.installed_registry:
                daily_registry = discover_installed_strategy_registry(
                    daily_provider.instrument_master()
                )
            else:
                daily_registry = discover_strategy_registry(
                    project_root, daily_provider.instrument_master()
                )
        else:
            raise SystemExit("daily-paper-run requires --fixture or --parquet-root")
        daily_manifest = run_daily_paper(
            daily_config,
            provider=daily_provider,
            registry=daily_registry,
            target_date=args.target_date,
            state_dir=args.state_dir,
            report_dir=args.report_dir,
            forward_eligibility=args.forward_eligibility,
            data_policy=args.data_policy,
            release_manifest=args.release_manifest,
            data_bundle_root=args.parquet_root or configured_bundle_root,
            technical_evidence_set=args.technical_evidence_set,
            strategy_filter=tuple(args.strategy) if args.strategy else None,
            portfolio_policy=args.portfolio_policy,
        )
        job_manifest = (
            (args.state_dir or daily_config.state_dir)
            / "jobs"
            / f"job_id={daily_manifest['job_id']}"
            / "manifest.json"
            if daily_manifest.get("job_id")
            else None
        )
        if job_manifest is not None and job_manifest.exists():
            render_daily_report(job_manifest, args.report_dir or daily_config.report_dir)
        print(json.dumps(daily_manifest, indent=2, sort_keys=True, ensure_ascii=False, default=str))
        return _daily_paper_exit_code(daily_manifest)
    if args.command == "lifecycle-approve":
        record = create_approval(
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            from_status=args.from_status,
            to_status=args.to_status,
            decision_run_id=args.decision_run_id,
            decision_sha256=args.decision_sha256,
            approver=args.approver,
            reason=args.reason,
            effective_from=datetime.fromisoformat(args.effective_from),
        )
        print(persist_approval(record, args.root))
        return 0
    if args.command == "lockbox-approve":
        lockbox_record = build_lockbox_from_run(
            args.run_root,
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            approver=args.approver,
            reason=args.reason,
            lockbox_end=args.lockbox_end,
        )
        print(persist_lockbox(lockbox_record, args.root))
        return 0
    if args.command == "evaluation-freeze":
        period_spec = yaml.safe_load(args.period_spec.read_text(encoding="utf-8"))
        if not isinstance(period_spec, dict):
            raise ValueError("period_spec must be a mapping")
        evaluation_record = build_evaluation_freeze(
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
        print(persist_evaluation_freeze(evaluation_record, args.output_root))
        return 0
    if args.command == "trial-census":
        path = build_trial_census_artifact(
            _read_frame(args.input),
            output_root=args.output_root,
            run_id=args.run_id,
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            source_evidence_id=args.source_evidence_id,
            observed_sharpe=args.observed_sharpe,
        )
        print(path)
        return 0
    if args.command == "data-governance-signoff":
        governance_record = build_data_governance_signoff(
            args.bundle_root,
            manifest=args.manifest,
            data_approver=args.data_approver,
            quality_approver=args.quality_approver,
            authorization_reference=args.authorization_reference,
            pit_statement=args.pit_statement,
            purpose=args.purpose,
            effective_at=args.effective_at,
        )
        print(persist_data_governance_signoff(governance_record, args.root))
        return 0
    if args.command == "activation-plan":
        plan = build_activation_plan(
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            lifecycle_status=args.lifecycle_status,
            desired_allocation=args.allocation,
            decision=args.decision,
            health_status=args.health_status,
            recommended_max_allocation=args.recommended_max_allocation,
        )
        if args.root is not None:
            print(persist_activation_plan(plan, args.root))
        else:
            print(json.dumps(plan.__dict__, indent=2, sort_keys=True))
        return 0
    if args.command == "dependency-verify":
        receipt = verify_installed_release(load_lock(args.lock), artifact_path=args.artifact)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt["status"] == "PASS" else 1
    if args.command == "dependency-lock":
        print(
            write_wheel_lock(
                args.artifact,
                args.output,
                package=args.package,
                api_contract=args.api_contract,
                source_commit=args.source_commit,
            )
        )
        return 0
    if args.command == "evidence-verify":
        receipt = verify_source_evidence(
            args.manifest,
            source_root=args.source_root,
            strategy_id=args.strategy_id,
        )
        print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
        return 0 if receipt["status"] == "PASS" else 1
    if args.command == "equivalence-verify":
        report = compare_signal_frames(
            _read_frame(args.expected),
            _read_frame(args.actual),
            strategy_id=args.strategy_id,
            strategy_version=args.strategy_version,
            source_evidence_id=args.source_evidence_id,
            min_precision=args.min_precision,
            min_recall=args.min_recall,
            max_weight_mae=args.max_weight_mae,
        )
        write_equivalence_report(report, args.output)
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
        return 0 if report["status"] == "PASS" else 1
    if args.command == "equivalence-approve":
        approval = build_equivalence_approval(
            args.candidate_report,
            strategy_id=args.strategy_id,
            strategy_version=args.strategy_version,
            source_evidence_id=args.source_evidence_id,
            timing_checked=args.timing_checked,
            source_independence_checked=args.source_independence_checked,
            universe_checked=args.universe_checked,
            ranking_checked=args.ranking_checked,
            weighting_checked=args.weighting_checked,
            decision=args.decision,
            reviewer=args.reviewer,
            reviewed_at=args.reviewed_at,
            notes=args.notes,
        )
        print(persist_equivalence_approval(approval, args.output_root))
        return 0
    if args.command == "data-governance-policy-approve":
        schemas: dict[str, str] = {}
        for item in args.dataset_schema:
            if "=" not in item:
                raise SystemExit("--dataset-schema must be NAME=VERSION")
            name, version = item.split("=", 1)
            schemas[name] = version
        policy_record = build_data_governance_policy(
            provider=args.provider,
            source_version=args.source_version,
            exporter_release=args.exporter_release,
            exporter_sha256=args.exporter_sha256,
            dataset_schemas=schemas,
            timezone=args.timezone,
            adjustment_policy=args.adjustment_policy,
            known_at_policy=args.known_at_policy,
            pit_policy=args.pit_policy,
            purpose=args.purpose,
            authorization_reference=args.authorization_reference,
            data_approver=args.data_approver,
            quality_approver=args.quality_approver,
            effective_from=args.effective_from,
            expires_at=args.expires_at,
        )
        print(persist_data_governance_policy(policy_record, args.output_root))
        return 0
    if args.command == "data-bundle-policy-verify":
        receipt = verify_data_policy(args.policy, args.bundle_root, args.manifest)
        if receipt.get("conformance_receipt"):
            persist_data_policy_receipt(receipt, args.policy.parent)
        print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
        return 0 if receipt["status"] == "PASS" else 1
    if args.command == "strategy-freeze":
        freeze_record = build_strategy_freeze(
            strategy_id=args.strategy_id,
            strategy_version=args.strategy_version,
            card_sha256=args.card_sha256,
            profile_sha256=args.profile_sha256,
            data_requirements_sha256=args.data_requirements_sha256,
            strategy_artifact_sha256=args.strategy_artifact_sha256,
            analysis_v2_artifact_sha256=args.analysis_v2_artifact_sha256,
            equivalence_approval=args.equivalence_approval,
            trial_census=args.trial_census,
            data_policy=args.data_policy,
            baseline_run=_resolve_baseline_run(args.baseline_run),
            observed_through=args.observed_through,
            forward_start_after=args.forward_start_after,
            execution_policy_id=args.execution_policy_id,
            execution_policy_version=args.execution_policy_version,
            approver=args.approver,
            reason=args.reason,
        )
        print(persist_strategy_freeze(freeze_record, args.output_root))
        return 0
    if args.command == "forward-eligibility-verify":
        eligibility_record = build_forward_eligibility(
            freeze=args.freeze,
            data_policy=args.data_policy,
            equivalence_approval=args.equivalence_approval,
            trial_census=args.trial_census,
            strategy_id=args.strategy_id,
            strategy_version=args.strategy_version,
            lifecycle_status=args.lifecycle_status,
            valid_from=args.valid_from,
            valid_until=args.valid_until,
            evidence_class=args.evidence_class,
        )
        print(persist_forward_eligibility(eligibility_record, args.output_root))
        return 0 if eligibility_record.allowed is True else 1
    if args.command == "golden-forward-prepare":
        output_root = args.output_root.resolve()
        output_root.mkdir(parents=True, exist_ok=True)
        source_config = args.source_config
        if source_config is None:
            source_config = args.project_root.resolve() / "config" / "data_sources.yaml"
        data_policy = build_data_technical_policy(
            args.bundle_root,
            source_config=source_config,
        )
        data_policy_path = persist_data_technical_policy(data_policy, output_root / "data_policy")
        # Re-read the immutable persisted bytes so downstream input hashes do
        # not depend on a new wall-clock timestamp on every preparation run.
        data_policy = json.loads(data_policy_path.read_text(encoding="utf-8"))
        candidate = json.loads(args.candidate_report.read_text(encoding="utf-8"))
        trial = json.loads(args.trial_census.read_text(encoding="utf-8"))
        release = json.loads(args.release_manifest.read_text(encoding="utf-8"))
        trial_matrix = args.trial_census.parent / "trial_matrix.csv"
        ai_audit = build_ai_audit(
            candidate_report=candidate,
            data_policy=data_policy,
            trial_census=trial,
            release_manifest=release,
            trial_matrix=trial_matrix,
        )
        ai_audit_path = persist_ai_audit(ai_audit, output_root / "ai_audit")
        ai_audit = json.loads(ai_audit_path.read_text(encoding="utf-8"))
        equivalence_audit = build_equivalence_audit(
            candidate,
            ai_audit,
            strategy_id=args.strategy_id,
            strategy_version=args.strategy_version,
            source_evidence_id=str(candidate.get("source_evidence_id", "")),
        )
        equivalence_path = persist_equivalence_audit(
            equivalence_audit, output_root / "equivalence"
        )
        freeze = build_automated_freeze(
            strategy_id=args.strategy_id,
            strategy_version=args.strategy_version,
            dependency_hashes=_automated_dependency_hashes(
                args.project_root.resolve(),
                strategy_id=args.strategy_id,
                strategy_version=args.strategy_version,
                profile_id=args.profile_id,
            ),
            data_policy=data_policy_path,
            equivalence_audit=equivalence_path,
            trial_census=args.trial_census,
            trial_matrix=trial_matrix,
            baseline_run=_resolve_baseline_run(args.baseline_run),
            release_manifest=args.release_manifest,
            observed_through=args.observed_through,
            forward_start_after=args.forward_start_after,
        )
        freeze_path = persist_automated_freeze(freeze, output_root / "freeze")
        eligibility = build_automated_eligibility(
            freeze=freeze_path,
            data_policy=data_policy_path,
            equivalence_audit=equivalence_path,
            ai_audit=ai_audit_path,
            trial_census=args.trial_census,
            trial_matrix=trial_matrix,
            release_manifest=args.release_manifest,
            strategy_id=args.strategy_id,
            strategy_version=args.strategy_version,
            valid_from=args.valid_from,
            valid_until=args.valid_until,
        )
        eligibility_path = persist_automated_eligibility(
            eligibility, output_root / "eligibility"
        )
        evidence_path = build_technical_evidence_set(
            root=output_root / "evidence_set",
            data_policy=data_policy_path,
            equivalence_audit=equivalence_path,
            ai_audit=ai_audit_path,
            trial_census=args.trial_census,
            freeze=freeze_path,
            eligibility=eligibility_path,
            release_manifest=args.release_manifest,
            candidate_report=args.candidate_report,
            trial_matrix=trial_matrix,
        )
        print(
            json.dumps(
                {
                    "status": "PASS" if eligibility.get("allowed") is True else "BLOCK",
                    "data_policy": str(data_policy_path),
                    "ai_audit": str(ai_audit_path),
                    "equivalence_audit": str(equivalence_path),
                    "freeze": str(freeze_path),
                    "eligibility": str(eligibility_path),
                    "evidence_set": str(evidence_path),
                    "hard_blocks": eligibility.get("hard_blocks", []),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if eligibility.get("allowed") is True else 1
    if args.command == "forward-book-replay":
        strategy_id = str(args.strategy_id)
        if (
            not strategy_id
            or "/" in strategy_id
            or "\\" in strategy_id
            or ".." in strategy_id
            or strategy_id in {".", ".."}
        ):
            print(
                json.dumps(
                    {
                        "status": "BLOCK",
                        "reason": "invalid_strategy_id",
                        "strategy_id": strategy_id,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        book_root = args.book_root
        strategy_root = book_root / f"strategy_id={strategy_id}"
        if (
            not book_root.is_dir()
            or not strategy_root.is_dir()
            or not any(strategy_root.glob("trade_date=*/plan_manifest.json"))
        ):
            print(
                json.dumps(
                    {
                        "status": "BLOCK",
                        "reason": "empty_forward_book",
                        "book_root": str(book_root),
                        "strategy_id": strategy_id,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        try:
            state = rebuild_forward_state(book_root, strategy_id, args.capital_base)
        except ForwardStateCorruptionError as exc:
            print(
                json.dumps(
                    {
                        "status": "BLOCK",
                        "reason": "forward_state_corruption",
                        "error": str(exc),
                        "strategy_id": strategy_id,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        print(
            json.dumps({"status": "PASS", **state.__dict__}, indent=2, sort_keys=True, default=str)
        )
        return 0
    if args.command == "portfolio-backtest":
        from .portfolio.backtest import run_portfolio_backtest

        bt_provider = ParquetETFProvider(
            args.parquet_root,
            require_manifest=bool(args.require_bundle_manifest),
        )
        bt_registry = (
            discover_installed_strategy_registry(bt_provider.instrument_master())
            if args.installed_registry
            else discover_strategy_registry(args.project_root, bt_provider.instrument_master())
        )
        uni_path = args.project_root.resolve() / "config" / "universe_memberships.yaml"
        receipt = run_portfolio_backtest(
            policy_path=args.portfolio_policy,
            provider=bt_provider,
            registry=bt_registry,
            output_root=args.output_root,
            run_id=args.run_id,
            start_date=args.start_date,
            end_date=args.end_date,
            initial_capital=float(args.initial_capital),
            universe_memberships_path=uni_path if uni_path.is_file() else None,
        )
        print(json.dumps(receipt, indent=2, sort_keys=True, default=str))
        return 0
    if args.command == "forward-periodic-review":
        frame = (
            _read_frame(args.pnl)
            if args.pnl is not None
            else load_forward_daily_pnl(args.book_root, args.strategy_id, job_root=args.job_root)
        )
        evidence_set_id = ""
        if args.technical_evidence_set is not None:
            evidence, evidence_paths = load_technical_evidence_set(args.technical_evidence_set)
            eligibility = json.loads(
                evidence_paths["eligibility"].read_text(encoding="utf-8")
            )
            id_mismatch = args.book_type == "strategy" and (
                evidence.get("strategy_id") != args.strategy_id
                or evidence.get("strategy_version") != args.version
            )
            if (
                id_mismatch
                or eligibility.get("allowed") is not True
                or eligibility.get("evidence_class") != "automated"
            ):
                raise SystemExit("technical evidence set is not eligible for this personal review")
            evidence_set_id = str(evidence.get("evidence_set_id", ""))
        run_path = run_periodic_review(
            frame,
            output_root=args.output_root,
            run_id=args.run_id,
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            previous_status="paper",
            min_sessions=args.min_sessions,
            forward=True,
            evidence_set_id=evidence_set_id,
        )
        result = review_forward_periodically(
            frame,
            strategy_id=args.strategy_id,
            strategy_version=args.version,
            previous_status="paper",
        )
        print(
            json.dumps(
                {"run_path": str(run_path), "board": result.board.to_dict("records")},
                default=str,
            )
        )
        return 0 if result.recommendation not in {"Kill", "Degrade"} else 1
    if args.command == "strategy-wheel-lock":
        print(write_strategy_wheel_lock(args.wheel_dir, args.output))
        return 0
    if args.command == "strategy-wheel-verify":
        receipt = verify_wheel_lock(args.lock, args.wheel_dir)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt["status"] == "PASS" else 1
    if args.command == "data-bundle-lock":
        bundle_schemas: dict[str, str] = {}
        for item in args.dataset_schema:
            if "=" not in item:
                raise SystemExit("--dataset-schema must be NAME=VERSION")
            name, version = item.split("=", 1)
            bundle_schemas[name] = version
        print(
            write_bundle_manifest(
                args.root,
                output=args.output,
                source_provider=args.source_provider,
                source_version=args.source_version,
                bundle_id=args.bundle_id,
                exporter_release=args.exporter_release,
                exporter_sha256=args.exporter_sha256,
                dataset_schemas=bundle_schemas,
                adjustment_policy=args.adjustment_policy,
                known_at_policy=args.known_at_policy,
                pit_policy=args.pit_policy,
            )
        )
        return 0
    if args.command == "data-bundle-verify":
        receipt = verify_bundle_manifest(args.root, args.manifest)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt["status"] == "PASS" else 1
    if args.command == "data-bundle-export":
        receipt = verify_installed_release(load_lock(args.analysis_v2_lock))
        if receipt["status"] != "PASS":
            raise SystemExit(json.dumps(receipt, indent=2, sort_keys=True))
        export_provider = AnalysisV2ETFProvider.from_public_api()
        bundle_manifest = export_bundle(
            export_provider,
            args.output_root,
            start=args.start,
            end=args.end,
            datasets=args.dataset,
            benchmark_id=args.benchmark_id,
            source_version=args.source_version,
        )
        print(bundle_manifest)
        return 0
    admission_rc = handle_admission_command(args)
    if admission_rc is not None:
        return admission_rc
    if args.command in {"registry-lock", "registry-verify"}:
        project_root = args.project_root.resolve()
        if args.parquet_root is not None:
            metadata = ParquetETFProvider(args.parquet_root).instrument_master()
        else:
            metadata = fixture_provider().instrument_master()
        lock_registry = (
            discover_installed_strategy_registry(metadata)
            if args.installed
            else discover_strategy_registry(project_root, metadata)
        )
        if args.command == "registry-lock":
            print(
                write_registry_lock(
                    lock_registry,
                    project_root=project_root,
                    output=args.output,
                    include_fixtures=args.include_fixtures,
                    require_passport=args.require_passport,
                    passports_dir=args.passports_dir,
                )
            )
            return 0
        receipt = verify_registry_lock(
            args.lock,
            lock_registry,
            project_root=project_root,
            include_fixtures=args.include_fixtures,
            require_passport=args.require_passport,
            verify_weights=args.verify_weights,
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt["status"] == "PASS" else 1
    project_root = args.project_root or Path.cwd()
    config = load_config(args.config)
    if args.run_id:
        config = replace(config, run_id=str(args.run_id))
    provider: ETFDataProvider
    registry: StrategyRegistry
    if args.fixture:
        provider = fixture_provider()
        registry = fixture_registry(project_root)
    elif args.parquet_root is not None:
        provider = ParquetETFProvider(
            args.parquet_root,
            require_manifest=args.require_bundle_manifest or config.require_bundle_manifest,
        )
        registry = discover_strategy_registry(project_root, provider.instrument_master())
    elif args.analysis_v2:
        receipt = verify_installed_release(load_lock(args.analysis_v2_lock))
        if receipt["status"] != "PASS":
            raise SystemExit(json.dumps(receipt, indent=2, sort_keys=True))
        provider = AnalysisV2ETFProvider.from_public_api()
        registry = discover_strategy_registry(project_root, provider.instrument_master())
    else:
        raise SystemExit("choose one of --fixture, --parquet-root or --analysis-v2")
    if args.installed_registry:
        registry = discover_installed_strategy_registry(provider.instrument_master())
    if not args.fixture:
        registry_receipt = verify_registry_lock(
            args.registry_lock,
            registry,
            project_root=project_root,
        )
        if registry_receipt["status"] != "PASS":
            raise SystemExit(json.dumps(registry_receipt, indent=2, sort_keys=True))
    run_path = evaluate_config(
        config,
        project_root=project_root,
        provider=provider,
        registry=registry,
    )
    print(run_path)
    return 0


def _read_frame(path: Path):
    if path.suffix == ".parquet":
        import pandas as pd

        return pd.read_parquet(path)
    import pandas as pd

    return pd.read_csv(path)


if __name__ == "__main__":
    raise SystemExit(main())
