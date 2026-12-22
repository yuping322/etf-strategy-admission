"""L1 governance, registry, lockbox, and supply-chain CLI subcommands."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from ..artifacts import sha256_json
from ..registry_capabilities import PRIMARY_DEFAULT_STRATEGY
from .common import (
    cli_attr,
    emit_json,
    emit_text,
    logger,
    parse_dataset_schemas,
)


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


def register_parsers(sub: Any) -> None:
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

    dependency = sub.add_parser("dependency-verify")
    dependency.add_argument("--lock", type=Path, required=True)
    dependency.add_argument("--artifact", type=Path, default=None)

    lock = sub.add_parser("dependency-lock")
    lock.add_argument("--artifact", type=Path, required=True)
    lock.add_argument("--output", type=Path, required=True)
    lock.add_argument("--package", default="analysis_v2")
    lock.add_argument("--api-contract", default="analysis_v2_public_api/1.0")
    lock.add_argument("--source-commit", default="")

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
    prepare.add_argument("--strategy-id", default=PRIMARY_DEFAULT_STRATEGY[0])
    prepare.add_argument("--strategy-version", default=PRIMARY_DEFAULT_STRATEGY[1])
    prepare.add_argument("--profile-id", default=PRIMARY_DEFAULT_STRATEGY[2])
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
    source_verify.add_argument("--config", type=Path, default=Path("config/data_sources.yaml"))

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


def handle_data_source_verify(args: argparse.Namespace) -> int:
    source_config = cli_attr("load_source_config")(args.config)
    emit_json(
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
    return 0


def handle_lifecycle_approve(args: argparse.Namespace) -> int:
    record = cli_attr("create_approval")(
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
    emit_text(cli_attr("persist_approval")(record, args.root))
    return 0


def handle_lockbox_approve(args: argparse.Namespace) -> int:
    lockbox_record = cli_attr("build_lockbox_from_run")(
        args.run_root,
        strategy_id=args.strategy_id,
        strategy_version=args.version,
        approver=args.approver,
        reason=args.reason,
        lockbox_end=args.lockbox_end,
    )
    emit_text(cli_attr("persist_lockbox")(lockbox_record, args.root))
    return 0


def handle_data_governance_signoff(args: argparse.Namespace) -> int:
    governance_record = cli_attr("build_data_governance_signoff")(
        args.bundle_root,
        manifest=args.manifest,
        data_approver=args.data_approver,
        quality_approver=args.quality_approver,
        authorization_reference=args.authorization_reference,
        pit_statement=args.pit_statement,
        purpose=args.purpose,
        effective_at=args.effective_at,
    )
    emit_text(cli_attr("persist_data_governance_signoff")(governance_record, args.root))
    return 0


def handle_dependency_verify(args: argparse.Namespace) -> int:
    receipt = cli_attr("verify_installed_release")(
        cli_attr("load_lock")(args.lock), artifact_path=args.artifact
    )
    emit_json(receipt, indent=2, sort_keys=True)
    return 0 if receipt["status"] == "PASS" else 1


def handle_dependency_lock(args: argparse.Namespace) -> int:
    emit_text(
        cli_attr("write_wheel_lock")(
            args.artifact,
            args.output,
            package=args.package,
            api_contract=args.api_contract,
            source_commit=args.source_commit,
        )
    )
    return 0


def handle_evidence_verify(args: argparse.Namespace) -> int:
    receipt = cli_attr("verify_source_evidence")(
        args.manifest,
        source_root=args.source_root,
        strategy_id=args.strategy_id,
    )
    emit_json(receipt, indent=2, sort_keys=True, ensure_ascii=False)
    return 0 if receipt["status"] == "PASS" else 1


def handle_data_governance_policy_approve(args: argparse.Namespace) -> int:
    schemas = parse_dataset_schemas(args.dataset_schema)
    policy_record = cli_attr("build_data_governance_policy")(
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
    emit_text(cli_attr("persist_data_governance_policy")(policy_record, args.output_root))
    return 0


def handle_data_bundle_policy_verify(args: argparse.Namespace) -> int:
    receipt = cli_attr("verify_data_policy")(args.policy, args.bundle_root, args.manifest)
    if receipt.get("conformance_receipt"):
        cli_attr("persist_data_policy_receipt")(receipt, args.policy.parent)
    emit_json(receipt, indent=2, sort_keys=True, ensure_ascii=False)
    return 0 if receipt["status"] == "PASS" else 1


def handle_strategy_freeze(args: argparse.Namespace) -> int:
    freeze_record = cli_attr("build_strategy_freeze")(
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
        baseline_run=cli_attr("_resolve_baseline_run")(args.baseline_run),
        observed_through=args.observed_through,
        forward_start_after=args.forward_start_after,
        execution_policy_id=args.execution_policy_id,
        execution_policy_version=args.execution_policy_version,
        approver=args.approver,
        reason=args.reason,
    )
    emit_text(cli_attr("persist_strategy_freeze")(freeze_record, args.output_root))
    return 0


def handle_forward_eligibility_verify(args: argparse.Namespace) -> int:
    eligibility_record = cli_attr("build_forward_eligibility")(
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
    emit_text(cli_attr("persist_forward_eligibility")(eligibility_record, args.output_root))
    return 0 if eligibility_record.allowed is True else 1


def handle_golden_forward_prepare(args: argparse.Namespace) -> int:
    output_root = args.output_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    source_config = args.source_config
    if source_config is None:
        source_config = args.project_root.resolve() / "config" / "data_sources.yaml"
    data_policy = cli_attr("build_data_technical_policy")(
        args.bundle_root,
        source_config=source_config,
    )
    data_policy_path = cli_attr("persist_data_technical_policy")(
        data_policy, output_root / "data_policy"
    )
    # Re-read the immutable persisted bytes so downstream input hashes do
    # not depend on a new wall-clock timestamp on every preparation run.
    data_policy = json.loads(data_policy_path.read_text(encoding="utf-8"))
    candidate = json.loads(args.candidate_report.read_text(encoding="utf-8"))
    trial = json.loads(args.trial_census.read_text(encoding="utf-8"))
    release = json.loads(args.release_manifest.read_text(encoding="utf-8"))
    trial_matrix = args.trial_census.parent / "trial_matrix.csv"
    ai_audit = cli_attr("build_ai_audit")(
        candidate_report=candidate,
        data_policy=data_policy,
        trial_census=trial,
        release_manifest=release,
        trial_matrix=trial_matrix,
    )
    ai_audit_path = cli_attr("persist_ai_audit")(ai_audit, output_root / "ai_audit")
    ai_audit = json.loads(ai_audit_path.read_text(encoding="utf-8"))
    equivalence_audit = cli_attr("build_equivalence_audit")(
        candidate,
        ai_audit,
        strategy_id=args.strategy_id,
        strategy_version=args.strategy_version,
        source_evidence_id=str(candidate.get("source_evidence_id", "")),
    )
    equivalence_path = cli_attr("persist_equivalence_audit")(
        equivalence_audit, output_root / "equivalence"
    )
    freeze = cli_attr("build_automated_freeze")(
        strategy_id=args.strategy_id,
        strategy_version=args.strategy_version,
        dependency_hashes=cli_attr("_automated_dependency_hashes")(
            args.project_root.resolve(),
            strategy_id=args.strategy_id,
            strategy_version=args.strategy_version,
            profile_id=args.profile_id,
        ),
        data_policy=data_policy_path,
        equivalence_audit=equivalence_path,
        trial_census=args.trial_census,
        trial_matrix=trial_matrix,
        baseline_run=cli_attr("_resolve_baseline_run")(args.baseline_run),
        release_manifest=args.release_manifest,
        observed_through=args.observed_through,
        forward_start_after=args.forward_start_after,
    )
    freeze_path = cli_attr("persist_automated_freeze")(freeze, output_root / "freeze")
    eligibility = cli_attr("build_automated_eligibility")(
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
    eligibility_path = cli_attr("persist_automated_eligibility")(
        eligibility, output_root / "eligibility"
    )
    evidence_path = cli_attr("build_technical_evidence_set")(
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
    logger.debug("Prepared golden forward evidence set: %s", evidence_path)
    emit_json(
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
    return 0 if eligibility.get("allowed") is True else 1


def handle_strategy_wheel_lock(args: argparse.Namespace) -> int:
    emit_text(cli_attr("write_strategy_wheel_lock")(args.wheel_dir, args.output))
    return 0


def handle_strategy_wheel_verify(args: argparse.Namespace) -> int:
    receipt = cli_attr("verify_wheel_lock")(args.lock, args.wheel_dir)
    emit_json(receipt, indent=2, sort_keys=True)
    return 0 if receipt["status"] == "PASS" else 1


def handle_data_bundle_lock(args: argparse.Namespace) -> int:
    bundle_schemas = parse_dataset_schemas(args.dataset_schema)
    emit_text(
        cli_attr("write_bundle_manifest")(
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


def handle_data_bundle_verify(args: argparse.Namespace) -> int:
    receipt = cli_attr("verify_bundle_manifest")(args.root, args.manifest)
    emit_json(receipt, indent=2, sort_keys=True)
    return 0 if receipt["status"] == "PASS" else 1


def handle_data_bundle_export(args: argparse.Namespace) -> int:
    receipt = cli_attr("verify_installed_release")(cli_attr("load_lock")(args.analysis_v2_lock))
    if receipt["status"] != "PASS":
        raise SystemExit(json.dumps(receipt, indent=2, sort_keys=True))
    export_provider = cli_attr("AnalysisV2ETFProvider").from_public_api()
    bundle_manifest = cli_attr("export_bundle")(
        export_provider,
        args.output_root,
        start=args.start,
        end=args.end,
        datasets=args.dataset,
        benchmark_id=args.benchmark_id,
        source_version=args.source_version,
    )
    emit_text(bundle_manifest)
    return 0


def handle_registry_lock_or_verify(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    if args.parquet_root is not None:
        metadata = cli_attr("ParquetETFProvider")(args.parquet_root).instrument_master()
    else:
        metadata = cli_attr("fixture_provider")().instrument_master()
    lock_registry = (
        cli_attr("discover_installed_strategy_registry")(metadata)
        if args.installed
        else cli_attr("discover_strategy_registry")(project_root, metadata)
    )
    if args.command == "registry-lock":
        emit_text(
            cli_attr("write_registry_lock")(
                lock_registry,
                project_root=project_root,
                output=args.output,
                include_fixtures=args.include_fixtures,
                require_passport=args.require_passport,
                passports_dir=args.passports_dir,
            )
        )
        return 0
    receipt = cli_attr("verify_registry_lock")(
        args.lock,
        lock_registry,
        project_root=project_root,
        include_fixtures=args.include_fixtures,
        require_passport=args.require_passport,
        verify_weights=args.verify_weights,
    )
    emit_json(receipt, indent=2, sort_keys=True)
    return 0 if receipt["status"] == "PASS" else 1


HANDLERS = {
    "lifecycle-approve": handle_lifecycle_approve,
    "lockbox-approve": handle_lockbox_approve,
    "data-governance-signoff": handle_data_governance_signoff,
    "data-governance-policy-approve": handle_data_governance_policy_approve,
    "data-bundle-policy-verify": handle_data_bundle_policy_verify,
    "data-bundle-lock": handle_data_bundle_lock,
    "data-bundle-verify": handle_data_bundle_verify,
    "data-source-verify": handle_data_source_verify,
    "data-bundle-export": handle_data_bundle_export,
    "dependency-verify": handle_dependency_verify,
    "dependency-lock": handle_dependency_lock,
    "registry-lock": handle_registry_lock_or_verify,
    "registry-verify": handle_registry_lock_or_verify,
    "evidence-verify": handle_evidence_verify,
    "strategy-wheel-lock": handle_strategy_wheel_lock,
    "strategy-wheel-verify": handle_strategy_wheel_verify,
    "strategy-freeze": handle_strategy_freeze,
    "forward-eligibility-verify": handle_forward_eligibility_verify,
    "golden-forward-prepare": handle_golden_forward_prepare,
}
