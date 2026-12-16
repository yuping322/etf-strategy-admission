"""Hash-bound governance evidence for official forward paper runs.

The artifacts in this module are deliberately separate from Strategy Cards.
Cards and wheels remain immutable strategy definitions; approvals are appended
as evidence records and selected explicitly by a run configuration.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from datetime import timezone as dt_timezone
from pathlib import Path
from typing import Any

from .artifacts import sha256_json, write_json
from .data.bundle import verify_bundle_manifest
from .primitives import load_strict_json


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _persist(payload: dict[str, Any], root: Path, prefix: str, identity: dict[str, Any]) -> Path:
    artifact_id = sha256_json(identity)[:20]
    path = root / f"{prefix}_id={artifact_id}" / f"{prefix}.json"
    if path.exists():
        existing = load_strict_json(path)
        if sha256_json(
            {key: value for key, value in existing.items() if key != "created_at"}
        ) != sha256_json({key: value for key, value in payload.items() if key != "created_at"}):
            raise FileExistsError(f"immutable governance artifact conflict: {path}")
        return path
    write_json(path, payload)
    return path


@dataclass(frozen=True)
class DataGovernancePolicy:
    policy_id: str
    provider: str
    source_version: str
    exporter_release: str
    exporter_sha256: str
    dataset_schemas: dict[str, str]
    timezone: str
    adjustment_policy: str
    known_at_policy: str
    pit_policy: str
    purpose: str
    authorization_reference: str
    data_approver: str
    quality_approver: str
    effective_from: str
    expires_at: str
    created_at: str
    schema_version: str = "data_governance_policy/2.0"
    status: str = "SIGNED"
    rule_version: str = "etf_data_governance_rules_v2"

    def payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EquivalenceApproval:
    approval_id: str
    strategy_id: str
    strategy_version: str
    source_evidence_id: str
    candidate_report_sha256: str
    expected_sha256: str
    actual_sha256: str
    timing_checked: bool
    source_independence_checked: bool
    universe_checked: bool
    ranking_checked: bool
    weighting_checked: bool
    decision: str
    reviewer: str
    reviewed_at: str
    notes: str
    schema_version: str = "equivalence_approval/1.0"
    rule_version: str = "etf_equivalence_rules_v2"

    def payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StrategyFreezeRecord:
    freeze_id: str
    strategy_id: str
    strategy_version: str
    card_sha256: str
    profile_sha256: str
    data_requirements_sha256: str
    strategy_artifact_sha256: str
    analysis_v2_artifact_sha256: str
    equivalence_approval_sha256: str
    trial_census_sha256: str
    data_policy_sha256: str
    baseline_run_sha256: str
    observed_through: str
    forward_start_after: str
    execution_policy_id: str
    execution_policy_version: str
    approver: str
    reason: str
    created_at: str
    schema_version: str = "strategy_freeze/1.0"
    rule_version: str = "etf_strategy_freeze_rules_v1"

    def payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ForwardEligibility:
    eligibility_id: str
    strategy_id: str
    strategy_version: str
    freeze_id: str
    freeze_sha256: str
    data_policy_id: str
    equivalence_approval_id: str
    trial_census_id: str
    lifecycle_status: str
    evidence_class: str
    allowed: bool
    hard_blocks: tuple[str, ...]
    valid_from: str
    valid_until: str
    created_at: str
    schema_version: str = "forward_eligibility/1.0"
    rule_version: str = "etf_forward_eligibility_rules_v1"

    def payload(self) -> dict[str, Any]:
        return asdict(self)


def build_data_governance_policy(
    *,
    provider: str,
    source_version: str,
    exporter_release: str,
    exporter_sha256: str,
    dataset_schemas: dict[str, str],
    timezone: str,
    adjustment_policy: str,
    known_at_policy: str,
    pit_policy: str,
    purpose: str,
    authorization_reference: str,
    data_approver: str,
    quality_approver: str,
    effective_from: str,
    expires_at: str,
) -> DataGovernancePolicy:
    values = {
        "provider": provider,
        "source_version": source_version,
        "exporter_release": exporter_release,
        "exporter_sha256": exporter_sha256,
        "purpose": purpose,
        "authorization_reference": authorization_reference,
        "data_approver": data_approver,
        "quality_approver": quality_approver,
        "effective_from": effective_from,
        "expires_at": expires_at,
    }
    missing = [key for key, value in values.items() if not str(value).strip()]
    if missing:
        raise ValueError(f"governance policy fields are required: {missing}")
    if authorization_reference.strip().lower() == "pending":
        raise ValueError("authorization_reference cannot be pending")
    identity = {
        **values,
        "dataset_schemas": dataset_schemas,
        "timezone": timezone,
        "adjustment_policy": adjustment_policy,
        "known_at_policy": known_at_policy,
        "pit_policy": pit_policy,
        "schema_version": "data_governance_policy/2.0",
        "rule_version": "etf_data_governance_rules_v2",
    }
    return DataGovernancePolicy(
        policy_id=sha256_json(identity)[:20],
        **values,
        dataset_schemas=dict(dataset_schemas),
        timezone=timezone,
        adjustment_policy=adjustment_policy,
        known_at_policy=known_at_policy,
        pit_policy=pit_policy,
        created_at=datetime.now(dt_timezone.utc).isoformat(),
    )


def persist_data_governance_policy(policy: DataGovernancePolicy, root: Path) -> Path:
    return _persist(
        policy.payload(),
        root,
        "data_governance_policy",
        {
            key: value
            for key, value in policy.payload().items()
            if key not in {"created_at", "policy_id"}
        },
    )


def verify_data_policy(
    policy_path: Path, bundle_root: Path, manifest: Path | None = None
) -> dict[str, Any]:
    raw = load_strict_json(policy_path)
    issues: list[str] = []
    receipt = verify_bundle_manifest(bundle_root, manifest)
    if receipt["status"] != "PASS":
        issues.extend(f"bundle:{item}" for item in receipt["issues"])
    if raw.get("schema_version") != "data_governance_policy/2.0":
        issues.append("unsupported_policy_schema")
    if raw.get("provider") != receipt.get("source_provider"):
        issues.append("provider_mismatch")
    if raw.get("source_version") != receipt.get("source_version"):
        issues.append("source_version_mismatch")
    if raw.get("status") != "SIGNED":
        issues.append("policy_not_signed")
    manifest_raw: dict[str, Any] = {}
    manifest_path = Path(manifest) if manifest is not None else bundle_root / "bundle_manifest.yaml"
    try:
        import yaml

        manifest_raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        manifest_raw = {}
    for field in (
        "exporter_release",
        "exporter_sha256",
        "adjustment_policy",
        "known_at_policy",
        "pit_policy",
    ):
        if raw.get(field) and not manifest_raw.get(field):
            issues.append(f"manifest_missing_{field}")
        elif raw.get(field) and raw.get(field) != manifest_raw.get(field):
            issues.append(f"{field}_mismatch")
    declared_schemas = raw.get("dataset_schemas", {})
    bundle_schemas = manifest_raw.get("dataset_schemas", {})
    if declared_schemas and not bundle_schemas:
        issues.append("manifest_missing_dataset_schemas")
    elif declared_schemas and declared_schemas != bundle_schemas:
        issues.append("dataset_schema_mismatch")
    now = datetime.now(dt_timezone.utc)
    for field, comparator in (("effective_from", "before"), ("expires_at", "after")):
        try:
            value = datetime.fromisoformat(str(raw[field]).replace("Z", "+00:00"))
            if value.tzinfo is None:
                value = value.replace(tzinfo=dt_timezone.utc)
            if comparator == "before" and now < value:
                issues.append("policy_not_yet_effective")
            if comparator == "after" and now > value:
                issues.append("policy_expired")
        except (KeyError, ValueError):
            issues.append(f"invalid_{field}")
    return {
        "status": "PASS" if not issues else "BLOCK",
        "policy_id": raw.get("policy_id", ""),
        "issues": issues,
        "conformance_receipt": {
            "policy_id": raw.get("policy_id", ""),
            "bundle_id": receipt.get("bundle_id", ""),
            "provider": receipt.get("source_provider", ""),
            "source_version": receipt.get("source_version", ""),
            "verified_at": datetime.now(dt_timezone.utc).isoformat(),
        },
    }


def persist_data_policy_receipt(receipt: dict[str, Any], root: Path) -> Path:
    """Persist a deterministic policy conformance receipt for a bundle."""
    conformance = dict(receipt.get("conformance_receipt", {}))
    identity = {key: value for key, value in conformance.items() if key != "verified_at"}
    path = root / f"data_policy_conformance_id={sha256_json(identity)[:20]}" / "receipt.json"
    payload = {
        "schema_version": "data_governance_conformance_receipt/1.0",
        "status": receipt.get("status", "BLOCK"),
        "issues": list(receipt.get("issues", [])),
        **conformance,
    }
    if path.exists():
        existing = load_strict_json(path)
        if sha256_json({k: v for k, v in existing.items() if k != "verified_at"}) != sha256_json(
            {k: v for k, v in payload.items() if k != "verified_at"}
        ):
            raise FileExistsError(f"immutable policy receipt conflict: {path}")
        return path
    write_json(path, payload)
    return path


def build_equivalence_approval(
    candidate_report: Path,
    *,
    strategy_id: str,
    strategy_version: str,
    source_evidence_id: str,
    timing_checked: bool,
    source_independence_checked: bool,
    universe_checked: bool,
    ranking_checked: bool,
    weighting_checked: bool,
    decision: str,
    reviewer: str,
    reviewed_at: str,
    notes: str,
) -> EquivalenceApproval:
    report = load_strict_json(candidate_report)
    if report.get("status") != "PASS":
        raise ValueError("candidate equivalence report must have status PASS")
    if (
        report.get("strategy_id") != strategy_id
        or report.get("strategy_version") != strategy_version
    ):
        raise ValueError("candidate equivalence identity mismatch")
    if report.get("source_evidence_id") != source_evidence_id:
        raise ValueError("candidate source evidence mismatch")
    if decision not in {"verified", "rejected"}:
        raise ValueError("equivalence decision must be verified or rejected")
    checks = [
        timing_checked,
        source_independence_checked,
        universe_checked,
        ranking_checked,
        weighting_checked,
    ]
    if decision == "verified" and not all(checks):
        raise ValueError("all equivalence review checks are required for verified")
    identity = {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "source_evidence_id": source_evidence_id,
        "candidate_report_sha256": _file_sha256(candidate_report),
        "expected_sha256": report.get("expected_sha256", ""),
        "actual_sha256": report.get("actual_sha256", ""),
        "decision": decision,
        "reviewer": reviewer,
        "reviewed_at": reviewed_at,
        "checks": checks,
        "rule_version": "etf_equivalence_rules_v2",
    }
    if not reviewer.strip() or not reviewed_at.strip():
        raise ValueError("reviewer and reviewed_at are required")
    return EquivalenceApproval(
        approval_id=sha256_json(identity)[:20],
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        source_evidence_id=source_evidence_id,
        candidate_report_sha256=identity["candidate_report_sha256"],
        expected_sha256=str(report.get("expected_sha256", "")),
        actual_sha256=str(report.get("actual_sha256", "")),
        timing_checked=timing_checked,
        source_independence_checked=source_independence_checked,
        universe_checked=universe_checked,
        ranking_checked=ranking_checked,
        weighting_checked=weighting_checked,
        decision=decision,
        reviewer=reviewer,
        reviewed_at=reviewed_at,
        notes=notes,
    )


def persist_equivalence_approval(approval: EquivalenceApproval, root: Path) -> Path:
    return _persist(
        approval.payload(),
        root,
        "equivalence_approval",
        {key: value for key, value in approval.payload().items() if key not in {"approval_id"}},
    )


def build_strategy_freeze(
    *,
    strategy_id: str,
    strategy_version: str,
    card_sha256: str,
    profile_sha256: str,
    data_requirements_sha256: str,
    strategy_artifact_sha256: str,
    analysis_v2_artifact_sha256: str,
    equivalence_approval: Path,
    trial_census: Path,
    data_policy: Path,
    baseline_run: Path,
    observed_through: str,
    forward_start_after: str,
    execution_policy_id: str,
    execution_policy_version: str,
    approver: str,
    reason: str,
) -> StrategyFreezeRecord:
    approval = load_strict_json(equivalence_approval)
    if approval.get("decision") != "verified":
        raise ValueError("strategy freeze requires verified equivalence approval")
    if (
        approval.get("strategy_id") != strategy_id
        or approval.get("strategy_version") != strategy_version
    ):
        raise ValueError("equivalence approval identity mismatch")
    trial = load_strict_json(trial_census)
    if str(trial.get("trial_census_status", trial.get("status", ""))) not in {
        "complete",
        "populated",
        "ok",
    }:
        raise ValueError("strategy freeze requires a complete trial census")
    if (trial.get("strategy_id") and trial.get("strategy_id") != strategy_id) or (
        trial.get("strategy_version") and trial.get("strategy_version") != strategy_version
    ):
        raise ValueError("trial census identity mismatch")
    if not (data_policy.exists() and baseline_run.exists()):
        raise FileNotFoundError("strategy freeze dependencies are missing")
    policy = load_strict_json(data_policy)
    if not isinstance(policy, dict) or policy.get("status") != "SIGNED":
        raise ValueError("strategy freeze requires a signed data policy")
    try:
        baseline_raw = load_strict_json(baseline_run)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("baseline run must be a readable immutable JSON artifact") from exc
    if not isinstance(baseline_raw, dict):
        raise ValueError("baseline run must be a readable immutable JSON artifact")
    if (baseline_raw.get("strategy_id") and baseline_raw.get("strategy_id") != strategy_id) or (
        baseline_raw.get("strategy_version")
        and baseline_raw.get("strategy_version") != strategy_version
    ):
        raise ValueError("baseline run identity mismatch")
    baseline_status = str(baseline_raw.get("status", baseline_raw.get("run_status", "PASS")))
    baseline_blocks = baseline_raw.get("hard_blocks", baseline_raw.get("hard_block_codes", []))
    if baseline_status in {"BLOCK", "FAILED", "DataBlocked"} or baseline_blocks:
        raise ValueError("strategy freeze baseline has hard blocks")
    required = {
        "card_sha256": card_sha256,
        "profile_sha256": profile_sha256,
        "data_requirements_sha256": data_requirements_sha256,
        "strategy_artifact_sha256": strategy_artifact_sha256,
        "analysis_v2_artifact_sha256": analysis_v2_artifact_sha256,
        "equivalence_approval_sha256": _file_sha256(equivalence_approval),
        "trial_census_sha256": _file_sha256(trial_census),
        "data_policy_sha256": _file_sha256(data_policy),
        "baseline_run_sha256": _file_sha256(baseline_run),
    }
    if not approver.strip() or not reason.strip():
        raise ValueError("freeze approver and reason are required")
    identity = {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        **required,
        "observed_through": observed_through,
        "forward_start_after": forward_start_after,
        "execution_policy_id": execution_policy_id,
        "execution_policy_version": execution_policy_version,
        "approver": approver,
        "reason": reason,
        "rule_version": "etf_strategy_freeze_rules_v1",
    }
    return StrategyFreezeRecord(
        freeze_id=sha256_json(identity)[:20],
        **required,
        created_at=datetime.now(dt_timezone.utc).isoformat(),
        **{
            key: identity[key]
            for key in (
                "strategy_id",
                "strategy_version",
                "observed_through",
                "forward_start_after",
                "execution_policy_id",
                "execution_policy_version",
                "approver",
                "reason",
            )
        },
    )


def persist_strategy_freeze(freeze: StrategyFreezeRecord, root: Path) -> Path:
    return _persist(
        freeze.payload(),
        root,
        "strategy_freeze",
        {
            key: value
            for key, value in freeze.payload().items()
            if key not in {"freeze_id", "created_at"}
        },
    )


def build_forward_eligibility(
    *,
    freeze: Path,
    data_policy: Path,
    equivalence_approval: Path,
    trial_census: Path,
    strategy_id: str,
    strategy_version: str,
    lifecycle_status: str,
    valid_from: str,
    valid_until: str,
    evidence_class: str = "official",
    hard_blocks: tuple[str, ...] = (),
) -> ForwardEligibility:
    freeze_raw = load_strict_json(freeze)
    policy_raw = load_strict_json(data_policy)
    approval_raw = load_strict_json(equivalence_approval)
    trial_raw = load_strict_json(trial_census)
    blocks = list(hard_blocks)
    if (
        freeze_raw.get("strategy_id") != strategy_id
        or freeze_raw.get("strategy_version") != strategy_version
    ):
        blocks.append("freeze_identity_mismatch")
    if (
        approval_raw.get("strategy_id") != strategy_id
        or approval_raw.get("strategy_version") != strategy_version
    ):
        blocks.append("equivalence_identity_mismatch")
    if (trial_raw.get("strategy_id") and trial_raw.get("strategy_id") != strategy_id) or (
        trial_raw.get("strategy_version") and trial_raw.get("strategy_version") != strategy_version
    ):
        blocks.append("trial_census_identity_mismatch")
    if approval_raw.get("decision") != "verified":
        blocks.append("equivalence_not_verified")
    if freeze_raw.get("equivalence_approval_sha256") != _file_sha256(equivalence_approval):
        blocks.append("freeze_equivalence_hash_mismatch")
    if freeze_raw.get("data_policy_sha256") != _file_sha256(data_policy):
        blocks.append("freeze_data_policy_hash_mismatch")
    if freeze_raw.get("trial_census_sha256") != _file_sha256(trial_census):
        blocks.append("freeze_trial_census_hash_mismatch")
    if policy_raw.get("status") != "SIGNED":
        blocks.append("data_policy_not_signed")
    if str(trial_raw.get("trial_census_status", trial_raw.get("status", ""))) not in {
        "complete",
        "populated",
        "ok",
    }:
        blocks.append("trial_census_incomplete")
    if lifecycle_status not in {"paper", "shadow", "small_live", "scale"}:
        blocks.append("lifecycle_not_paper")
    try:
        start_value = datetime.fromisoformat(valid_from.replace("Z", "+00:00"))
        end_value = datetime.fromisoformat(valid_until.replace("Z", "+00:00"))
        if start_value.tzinfo is None:
            start_value = start_value.replace(tzinfo=dt_timezone.utc)
        if end_value.tzinfo is None:
            end_value = end_value.replace(tzinfo=dt_timezone.utc)
        if start_value >= end_value:
            blocks.append("invalid_validity_window")
    except ValueError:
        blocks.append("invalid_validity_window")
    allowed = not blocks
    identity = {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "freeze_sha256": _file_sha256(freeze),
        "data_policy_id": policy_raw.get("policy_id", ""),
        "equivalence_approval_id": approval_raw.get("approval_id", ""),
        "trial_census_id": trial_raw.get("run_id", trial_raw.get("trial_census_id", "")),
        "lifecycle_status": lifecycle_status,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "allowed": allowed,
        "hard_blocks": list(dict.fromkeys(blocks)),
        "rule_version": "etf_forward_eligibility_rules_v1",
    }
    return ForwardEligibility(
        eligibility_id=sha256_json(identity)[:20],
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        freeze_id=str(freeze_raw.get("freeze_id", "")),
        freeze_sha256=identity["freeze_sha256"],
        data_policy_id=str(policy_raw.get("policy_id", "")),
        equivalence_approval_id=str(approval_raw.get("approval_id", "")),
        trial_census_id=str(identity["trial_census_id"]),
        lifecycle_status=lifecycle_status,
        evidence_class=evidence_class,
        allowed=allowed,
        hard_blocks=tuple(dict.fromkeys(blocks)),
        valid_from=valid_from,
        valid_until=valid_until,
        created_at=datetime.now(dt_timezone.utc).isoformat(),
    )


def persist_forward_eligibility(eligibility: ForwardEligibility, root: Path) -> Path:
    return _persist(
        eligibility.payload(),
        root,
        "forward_eligibility",
        {
            key: value
            for key, value in eligibility.payload().items()
            if key not in {"eligibility_id", "created_at"}
        },
    )


def load_json_artifact(path: Path) -> dict[str, Any]:
    return load_strict_json(path)


__all__ = [
    "DataGovernancePolicy",
    "EquivalenceApproval",
    "ForwardEligibility",
    "StrategyFreezeRecord",
    "build_data_governance_policy",
    "build_equivalence_approval",
    "build_forward_eligibility",
    "build_strategy_freeze",
    "load_json_artifact",
    "persist_data_governance_policy",
    "persist_data_policy_receipt",
    "persist_equivalence_approval",
    "persist_forward_eligibility",
    "persist_strategy_freeze",
    "verify_data_policy",
]
