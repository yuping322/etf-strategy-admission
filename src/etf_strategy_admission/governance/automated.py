"""Fully automated technical evidence for personal ETF paper forward.

This module is intentionally separate from the legacy human-approval contracts
in :mod:`governance.manual`.  Personal forward is a technical, hash-bound workflow:
it does not claim to certify data licensing and it does not require a person to
approve a transition.  Deterministic checks are authoritative; the automated
judge may add findings or block a run, but it can never override a hard block.
"""

from __future__ import annotations

import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from ..ai_judge import run_structured_judge
from ..artifacts import sha256_file, sha256_json
from ..data.bundle import verify_bundle_manifest
from ..data.source_adapters import load_source_config
from ..primitives import load_strict_json
from .baseline import check_baseline
from .store import _file_sha256, persist_immutable_artifact


def _persist(payload: dict[str, Any], root: Path, prefix: str, identity: dict[str, Any]) -> Path:
    return persist_immutable_artifact(
        payload,
        root,
        prefix,
        identity,
        conflict_label="automated",
    )


DATA_POLICY_SCHEMA = "data_technical_policy/1.0"


EQUIVALENCE_SCHEMA = "equivalence_audit/2.0"


AI_AUDIT_SCHEMA = "ai_audit/1.0"


FREEZE_SCHEMA = "strategy_freeze/2.0"


ELIGIBILITY_SCHEMA = "forward_eligibility/2.0"


EVIDENCE_SET_SCHEMA = "technical_evidence_set/1.0"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_json(path: Path) -> dict[str, Any]:
    return load_strict_json(path)


def _read_yaml(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"expected mapping: {path}")
    return raw


def _number(value: Any, default: float = float("nan")) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _trial_matrix_receipt(path: Path, trial_census: dict[str, Any]) -> tuple[str, list[str]]:
    """Validate the explicit trial matrix instead of inferring trials from returns."""
    if not path.is_file():
        return "", ["trial_matrix_missing"]
    required = {
        "trial_id",
        "run_id",
        "profile_id",
        "config_sha256",
        "run_manifest_sha256",
        "source_evidence_id",
        "run_status",
        "start",
        "end",
    }
    issues: list[str] = []
    rows = list(csv.DictReader(path.open("r", encoding="utf-8", newline="")))
    if not rows:
        issues.append("trial_matrix_empty")
        return _file_sha256(path), issues
    missing = sorted(required - set(rows[0]))
    if missing:
        issues.append(f"trial_matrix_missing_columns:{','.join(missing)}")
    trial_ids = [str(row.get("trial_id", "")).strip() for row in rows]
    if any(not value for value in trial_ids):
        issues.append("trial_matrix_trial_id_missing")
    if len(set(trial_ids)) != len(trial_ids):
        issues.append("trial_matrix_duplicate_trial_id")
    for row in rows:
        for field in (
            "run_id",
            "profile_id",
            "config_sha256",
            "run_manifest_sha256",
            "source_evidence_id",
        ):
            if not str(row.get(field, "")).strip():
                issues.append(f"trial_matrix_{field}_missing")
        if str(row.get("run_status", "")).upper() != "COMPLETE":
            issues.append(f"trial_matrix_run_not_complete:{row.get('trial_id', '')}")
    declared = trial_census.get("trial_count_total")
    if declared is not None and _number(declared, -1) != len(rows):
        issues.append("trial_matrix_count_mismatch")
    expected_source = str(trial_census.get("source_evidence_id", ""))
    if expected_source and any(
        str(row.get("source_evidence_id", "")) != expected_source for row in rows
    ):
        issues.append("trial_matrix_source_evidence_mismatch")
    return _file_sha256(path), sorted(set(issues))


def build_data_technical_policy(
    bundle_root: Path,
    *,
    source_config: Path | None = None,
    license_status: str = "not_assessed",
    usage_scope: str = "personal_research_and_paper_only",
) -> dict[str, Any]:
    """Build a technical-only policy from an immutable bundle manifest."""
    receipt = verify_bundle_manifest(bundle_root)
    manifest_path = bundle_root / "bundle_manifest.yaml"
    manifest = _read_yaml(manifest_path)
    hard_blocks = [f"bundle:{item}" for item in receipt.get("issues", [])]
    reconstruction_path = bundle_root / "pit_reconstruction.json"
    if reconstruction_path.exists():
        try:
            reconstruction = _read_json(reconstruction_path)
            if not isinstance(reconstruction, dict):
                hard_blocks.append("pit_reconstruction_metadata_invalid")
            elif reconstruction.get("use_scope") == "engineering_historical_backtest_only":
                hard_blocks.append("engineering_reconstruction_not_forward_eligible")
            else:
                hard_blocks.append("pit_reconstruction_scope_invalid")
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            hard_blocks.append("pit_reconstruction_metadata_invalid")
    for field in (
        "source_provider",
        "source_version",
        "exporter_release",
        "exporter_sha256",
        "adjustment_policy",
        "known_at_policy",
        "pit_policy",
    ):
        if not str(manifest.get(field, "")).strip():
            hard_blocks.append(f"manifest_metadata_missing:{field}")
    market_path = bundle_root / "etf_market_daily.parquet"
    if market_path.exists():
        market = pd.read_parquet(market_path)
        if "known_at" not in market.columns:
            hard_blocks.append("etf_market_daily_known_at_missing")
        elif pd.to_datetime(market["known_at"], errors="coerce").isna().any():
            hard_blocks.append("etf_market_daily_known_at_invalid")
    else:
        hard_blocks.append("etf_market_daily_file_missing")
    source_config_sha256 = ""
    source_config_schema = ""
    configured_source_ids: list[str] = []
    if source_config is not None:
        source_path = source_config.expanduser().resolve()
        if not source_path.is_file():
            hard_blocks.append("source_config_missing")
        else:
            try:
                source_raw = load_source_config(source_path)
                source_config_sha256 = sha256_file(source_path)
                source_config_schema = str(source_raw.get("schema_version", ""))
                configured_source_ids = sorted(
                    str(item.get("source_id", ""))
                    for item in source_raw.get("sources", [])
                    if isinstance(item, dict)
                )
                configured_tokens = {
                    token.lower()
                    for item in source_raw.get("sources", [])
                    if isinstance(item, dict)
                    for token in (
                        str(item.get("source_id", "")),
                        str(item.get("adapter", "")),
                        str(item.get("provider", "")),
                    )
                    if token.strip()
                }
                provider_tokens = {
                    token.strip().lower()
                    for token in str(
                        manifest.get("source_provider", receipt.get("source_provider", ""))
                    ).split("+")
                    if token.strip()
                }
                if not provider_tokens.issubset(configured_tokens):
                    hard_blocks.append("source_config_provider_mismatch")
            except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
                hard_blocks.append(f"source_config_invalid:{type(exc).__name__}")
    policy = {
        "schema_version": DATA_POLICY_SCHEMA,
        "policy_id": "",
        "technical_status": (
            "PASS" if not hard_blocks and receipt.get("status") == "PASS" else "BLOCK"
        ),
        "hard_blocks": sorted(set(hard_blocks)),
        "license_status": license_status,
        "usage_scope": usage_scope,
        "bundle_id": receipt.get("bundle_id", manifest.get("bundle_id", "")),
        "bundle_manifest_sha256": _file_sha256(manifest_path),
        "provider": receipt.get("source_provider", manifest.get("source_provider", "")),
        "source_version": receipt.get("source_version", manifest.get("source_version", "")),
        "exporter_release": manifest.get("exporter_release", ""),
        "exporter_sha256": manifest.get("exporter_sha256", ""),
        "dataset_schemas": manifest.get("dataset_schemas", {}),
        "timezone": "Asia/Shanghai",
        "adjustment_policy": manifest.get("adjustment_policy", ""),
        "known_at_policy": manifest.get("known_at_policy", ""),
        "pit_policy": manifest.get("pit_policy", ""),
        "dataset_readiness_policy": (
            manifest.get("dataset_readiness", {}).get("policy_version", "")
            if isinstance(manifest.get("dataset_readiness", {}), dict)
            else ""
        ),
        "dataset_readiness": manifest.get("dataset_readiness", {}),
        "source_config_sha256": source_config_sha256,
        "source_config_schema": source_config_schema,
        "configured_source_ids": configured_source_ids,
        "generation_mode": "automatic",
        "generator": "automated_governance_v1",
        "created_at": _now(),
    }
    identity = {
        key: value for key, value in policy.items() if key not in {"policy_id", "created_at"}
    }
    policy["policy_id"] = sha256_json(identity)[:20]
    return policy


def persist_data_technical_policy(policy: dict[str, Any], root: Path) -> Path:
    return _persist(
        policy,
        root,
        "data_technical_policy",
        {key: value for key, value in policy.items() if key not in {"policy_id", "created_at"}},
    )


def build_ai_audit(
    *,
    candidate_report: dict[str, Any],
    data_policy: dict[str, Any],
    trial_census: dict[str, Any],
    release_manifest: dict[str, Any],
    trial_matrix: Path | None = None,
) -> dict[str, Any]:
    """Run the deterministic automated judge used by personal forward.

    The judge has an explicit provider/model identity so a later model-backed
    adapter can replace it without changing the artifact contract.  A missing
    or malformed input is always a BLOCK, never a guessed approval.
    """
    checks: dict[str, str] = {}
    checks["candidate_status"] = "PASS" if candidate_report.get("status") == "PASS" else "BLOCK"
    checks["data_policy"] = "PASS" if data_policy.get("technical_status") == "PASS" else "BLOCK"
    checks["trial_census"] = (
        "PASS"
        if trial_census.get("trial_census_status", trial_census.get("status"))
        in {"populated", "complete", "ok"}
        else "BLOCK"
    )
    if (
        candidate_report.get("strategy_id")
        and trial_census.get("strategy_id")
        and candidate_report.get("strategy_id") != trial_census.get("strategy_id")
    ):
        checks["trial_census_strategy_id_mismatch"] = "BLOCK"
    if (
        candidate_report.get("strategy_version")
        and trial_census.get("strategy_version")
        and candidate_report.get("strategy_version") != trial_census.get("strategy_version")
    ):
        checks["trial_census_strategy_version_mismatch"] = "BLOCK"
    trial_matrix_sha256 = ""
    if trial_matrix is not None:
        trial_matrix_sha256, matrix_issues = _trial_matrix_receipt(trial_matrix, trial_census)
        checks["trial_matrix"] = "PASS" if not matrix_issues else "BLOCK"
    else:
        matrix_issues = []
    checks["release_manifest"] = "PASS" if release_manifest.get("release_sha256") else "BLOCK"
    thresholds = candidate_report.get("thresholds", {})
    checks["precision"] = (
        "PASS"
        if _number(candidate_report.get("precision"))
        >= _number(thresholds.get("min_precision", 0.99), 0.99)
        else "BLOCK"
    )
    checks["recall"] = (
        "PASS"
        if _number(candidate_report.get("recall"))
        >= _number(thresholds.get("min_recall", 0.99), 0.99)
        else "BLOCK"
    )
    checks["jaccard"] = "PASS" if _number(candidate_report.get("jaccard")) >= 0.99 else "BLOCK"
    weight_status = str(candidate_report.get("weight_status", "NOT_APPLICABLE"))
    checks["weighting"] = "PASS" if weight_status in {"PASS", "NOT_APPLICABLE"} else "BLOCK"
    hard_blocks = [name for name, status in checks.items() if status != "PASS"]
    hard_blocks.extend(matrix_issues)
    technical_status = "PASS" if not hard_blocks else "BLOCK"
    input_hashes = {
        "candidate_report": sha256_json(candidate_report),
        "data_policy": sha256_json(data_policy),
        "trial_census": sha256_json(trial_census),
        "release_manifest": sha256_json(release_manifest),
        "trial_matrix": trial_matrix_sha256,
    }
    attestation = {
        "engine": "pending",
        "checks": checks,
        "input_hashes": input_hashes,
        "recommendation": "pending",
    }
    model_payload = {
        "candidate_report": candidate_report,
        "data_policy": data_policy,
        "trial_census": trial_census,
        "release_manifest": release_manifest,
        "checks": checks,
        "input_hashes": input_hashes,
    }
    model = run_structured_judge(
        model_payload,
        technical_status=technical_status,
        technical_blocks=sorted(set(hard_blocks)),
    )
    hard_blocks.extend(str(item) for item in model.get("findings", []))
    raw_confidence = model.get("confidence", 0.0)
    try:
        confidence_value = (
            float("nan") if isinstance(raw_confidence, bool) else float(raw_confidence)
        )
    except (TypeError, ValueError):
        confidence_value = float("nan")
    if not math.isfinite(confidence_value) or not 0.0 <= confidence_value <= 1.0:
        confidence_value = 0.0
        hard_blocks.append("ai_judge_confidence_invalid")
        status = "BLOCK"
    else:
        status = (
            "PASS" if technical_status == "PASS" and model.get("decision") == "PASS" else "BLOCK"
        )
    attestation.update(
        {
            "engine": model.get("engine", ""),
            "recommendation": "CONTINUE" if status == "PASS" else "BLOCK",
            "model_response_sha256": model.get("response_sha256", ""),
        }
    )
    return {
        "schema_version": AI_AUDIT_SCHEMA,
        "audit_id": "",
        "audit_status": status,
        "auditor_type": "automated_ai_judge",
        "engine": model.get("engine", ""),
        "model_id": model.get("model_id", ""),
        "prompt_sha256": model.get("prompt_sha256", ""),
        "input_hashes": input_hashes,
        "attestation_sha256": sha256_json(attestation),
        "checks": checks,
        "hard_blocks": sorted(set(hard_blocks)),
        "recommendation": "CONTINUE" if status == "PASS" else "BLOCK",
        "confidence": confidence_value,
        "model_findings": list(model.get("findings", [])),
        "adapter_status": model.get("adapter_status", ""),
        "created_at": _now(),
    }


def persist_ai_audit(audit: dict[str, Any], root: Path) -> Path:
    identity = {key: value for key, value in audit.items() if key not in {"audit_id", "created_at"}}
    audit["audit_id"] = sha256_json(identity)[:20]
    return _persist(
        audit,
        root,
        "ai_audit",
        {key: value for key, value in audit.items() if key not in {"audit_id", "created_at"}},
    )


def build_equivalence_audit(
    candidate_report: dict[str, Any],
    ai_audit: dict[str, Any],
    *,
    strategy_id: str,
    strategy_version: str,
    source_evidence_id: str,
) -> dict[str, Any]:
    candidate_sha = sha256_json(candidate_report)
    hard_blocks: list[str] = []
    if candidate_report.get("status") != "PASS":
        hard_blocks.append("candidate_report_not_pass")
    if ai_audit.get("audit_status") != "PASS":
        hard_blocks.append("ai_audit_not_pass")
    if (
        candidate_report.get("strategy_id") is not None
        and candidate_report.get("strategy_id") != strategy_id
    ):
        hard_blocks.append("candidate_strategy_id_mismatch")
    if (
        candidate_report.get("strategy_version") is not None
        and candidate_report.get("strategy_version") != strategy_version
    ):
        hard_blocks.append("candidate_strategy_version_mismatch")
    if (
        candidate_report.get("source_evidence_id") is not None
        and candidate_report.get("source_evidence_id") != source_evidence_id
    ):
        hard_blocks.append("candidate_source_evidence_mismatch")
    ai_input_hashes = ai_audit.get("input_hashes")
    if (
        not isinstance(ai_input_hashes, dict)
        or ai_input_hashes.get("candidate_report") != candidate_sha
    ):
        hard_blocks.append("ai_audit_candidate_report_hash_mismatch")
    allowed = not hard_blocks
    payload = {
        "schema_version": EQUIVALENCE_SCHEMA,
        "audit_id": "",
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "source_evidence_id": source_evidence_id,
        "candidate_report_sha256": candidate_sha,
        "candidate_status": candidate_report.get("status", "BLOCK"),
        "decision": "verified" if allowed else "rejected",
        "equivalence_status": "verified" if allowed else "rejected",
        "deterministic_checks": {
            "precision": candidate_report.get("precision"),
            "recall": candidate_report.get("recall"),
            "jaccard": candidate_report.get("jaccard"),
            "weight_mae": candidate_report.get("weight_mae"),
            "expected_sha256": candidate_report.get("expected_sha256", ""),
            "actual_sha256": candidate_report.get("actual_sha256", ""),
        },
        "ai_audit_id": ai_audit.get("audit_id", ""),
        "ai_audit_status": ai_audit.get("audit_status", "BLOCK"),
        "human_review_required": False,
        "generation_mode": "automatic",
        "hard_blocks": hard_blocks,
        "created_at": _now(),
    }
    identity = {
        key: value for key, value in payload.items() if key not in {"audit_id", "created_at"}
    }
    payload["audit_id"] = sha256_json(identity)[:20]
    return payload


def persist_equivalence_audit(audit: dict[str, Any], root: Path) -> Path:
    return _persist(
        audit,
        root,
        "equivalence_audit",
        {key: value for key, value in audit.items() if key not in {"audit_id", "created_at"}},
    )


def build_automated_freeze(
    *,
    strategy_id: str,
    strategy_version: str,
    dependency_hashes: dict[str, str],
    data_policy: Path,
    equivalence_audit: Path,
    trial_census: Path,
    trial_matrix: Path | None = None,
    baseline_run: Path,
    release_manifest: Path,
    observed_through: str,
    forward_start_after: str,
) -> dict[str, Any]:
    policy = _read_json(data_policy)
    equivalence = _read_json(equivalence_audit)
    trial = _read_json(trial_census)
    baseline = _read_json(baseline_run)
    blocks: list[str] = []
    if policy.get("technical_status") != "PASS":
        blocks.append("data_technical_policy_blocked")
    if equivalence.get("decision") != "verified":
        blocks.append("equivalence_audit_blocked")
    if equivalence.get("strategy_id") != strategy_id:
        blocks.append("equivalence_strategy_id_mismatch")
    if equivalence.get("strategy_version") != strategy_version:
        blocks.append("equivalence_strategy_version_mismatch")
    for name, artifact in (("trial_census", trial), ("baseline", baseline)):
        if artifact.get("strategy_id") != strategy_id:
            blocks.append(f"{name}_strategy_id_mismatch")
        if artifact.get("strategy_version") != strategy_version:
            blocks.append(f"{name}_strategy_version_mismatch")
    if trial.get("trial_census_status", trial.get("status")) not in {"populated", "complete", "ok"}:
        blocks.append("trial_census_incomplete")
    if trial_matrix is not None:
        _, matrix_issues = _trial_matrix_receipt(trial_matrix, trial)
        blocks.extend(matrix_issues)
    blocks.extend(
        check_baseline(
            baseline_run,
            baseline,
            trial,
            trial_matrix,
            dependency_hashes.get("profile_sha256", ""),
            observed_through,
        )
    )
    if not release_manifest.exists():
        blocks.append("release_manifest_missing")
    payload = {
        "schema_version": FREEZE_SCHEMA,
        "freeze_id": "",
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "dependency_hashes": dict(dependency_hashes),
        "data_policy_sha256": _file_sha256(data_policy),
        "equivalence_audit_sha256": _file_sha256(equivalence_audit),
        "trial_census_sha256": _file_sha256(trial_census),
        "trial_matrix_sha256": (
            _file_sha256(trial_matrix) if trial_matrix and trial_matrix.exists() else ""
        ),
        "baseline_binding": "decision_trial_v1",
        "baseline_run_sha256": _file_sha256(baseline_run),
        "release_manifest_sha256": (
            _file_sha256(release_manifest) if release_manifest.exists() else ""
        ),
        "observed_through": observed_through,
        "forward_start_after": forward_start_after,
        "generation_mode": "automatic",
        "technical_status": "PASS" if not blocks else "BLOCK",
        "hard_blocks": blocks,
        "created_at": _now(),
    }
    identity = {
        key: value for key, value in payload.items() if key not in {"freeze_id", "created_at"}
    }
    payload["freeze_id"] = sha256_json(identity)[:20]
    return payload


def persist_automated_freeze(freeze: dict[str, Any], root: Path) -> Path:
    return _persist(
        freeze,
        root,
        "strategy_freeze",
        {key: value for key, value in freeze.items() if key not in {"freeze_id", "created_at"}},
    )


def build_automated_eligibility(
    *,
    freeze: Path,
    data_policy: Path,
    equivalence_audit: Path,
    ai_audit: Path,
    trial_census: Path,
    trial_matrix: Path | None = None,
    release_manifest: Path,
    strategy_id: str,
    strategy_version: str,
    valid_from: str,
    valid_until: str,
) -> dict[str, Any]:
    freeze_raw = _read_json(freeze)
    policy_raw = _read_json(data_policy)
    equivalence_raw = _read_json(equivalence_audit)
    ai_raw = _read_json(ai_audit)
    trial_raw = _read_json(trial_census)
    release_raw = _read_json(release_manifest)
    blocks = list(freeze_raw.get("hard_blocks", []))
    if freeze_raw.get("strategy_id") != strategy_id:
        blocks.append("freeze_strategy_id_mismatch")
    if freeze_raw.get("strategy_version") != strategy_version:
        blocks.append("freeze_strategy_version_mismatch")
    if equivalence_raw.get("strategy_id") != strategy_id:
        blocks.append("equivalence_strategy_id_mismatch")
    if equivalence_raw.get("strategy_version") != strategy_version:
        blocks.append("equivalence_strategy_version_mismatch")
    if trial_raw.get("strategy_id") and trial_raw.get("strategy_id") != strategy_id:
        blocks.append("trial_census_strategy_id_mismatch")
    if trial_raw.get("strategy_version") and trial_raw.get("strategy_version") != strategy_version:
        blocks.append("trial_census_strategy_version_mismatch")
    if freeze_raw.get("baseline_binding") != "decision_trial_v1" or trial_matrix is None:
        blocks.append("freeze_baseline_unverified")
    if freeze_raw.get("technical_status") != "PASS":
        blocks.append("freeze_blocked")
    if policy_raw.get("technical_status") != "PASS":
        blocks.append("data_policy_blocked")
    if equivalence_raw.get("decision") != "verified":
        blocks.append("equivalence_blocked")
    if ai_raw.get("audit_status") != "PASS":
        blocks.append("ai_audit_blocked")
    if not equivalence_raw.get("ai_audit_id") or equivalence_raw.get("ai_audit_id") != ai_raw.get(
        "audit_id"
    ):
        blocks.append("equivalence_ai_audit_id_mismatch")
    ai_input_hashes = ai_raw.get("input_hashes")
    if not isinstance(ai_input_hashes, dict):
        blocks.append("ai_audit_input_hashes_missing")
    else:
        if ai_input_hashes.get("data_policy") != sha256_json(policy_raw):
            blocks.append("ai_audit_data_policy_hash_mismatch")
        if ai_input_hashes.get("trial_census") != sha256_json(trial_raw):
            blocks.append("ai_audit_trial_census_hash_mismatch")
        if ai_input_hashes.get("release_manifest") != sha256_json(release_raw):
            blocks.append("ai_audit_release_manifest_hash_mismatch")
        if ai_input_hashes.get("candidate_report") != equivalence_raw.get(
            "candidate_report_sha256"
        ):
            blocks.append("ai_audit_candidate_report_hash_mismatch")
        if trial_matrix is not None and ai_input_hashes.get("trial_matrix") != _file_sha256(
            trial_matrix
        ):
            blocks.append("ai_audit_trial_matrix_hash_mismatch")
    if trial_raw.get("trial_census_status", trial_raw.get("status")) not in {
        "populated",
        "complete",
        "ok",
    }:
        blocks.append("trial_census_incomplete")
    if not release_raw.get("release_sha256"):
        blocks.append("release_manifest_invalid")
    if freeze_raw.get("data_policy_sha256") != _file_sha256(data_policy):
        blocks.append("freeze_data_policy_hash_mismatch")
    if freeze_raw.get("equivalence_audit_sha256") != _file_sha256(equivalence_audit):
        blocks.append("freeze_equivalence_hash_mismatch")
    if freeze_raw.get("trial_census_sha256") != _file_sha256(trial_census):
        blocks.append("freeze_trial_census_hash_mismatch")
    if trial_matrix is not None and freeze_raw.get("trial_matrix_sha256") != _file_sha256(
        trial_matrix
    ):
        blocks.append("freeze_trial_matrix_hash_mismatch")
    if freeze_raw.get("release_manifest_sha256") != _file_sha256(release_manifest):
        blocks.append("freeze_release_hash_mismatch")
    try:
        start_value = datetime.fromisoformat(valid_from.replace("Z", "+00:00"))
        end_value = datetime.fromisoformat(valid_until.replace("Z", "+00:00"))
        if start_value.tzinfo is None:
            start_value = start_value.replace(tzinfo=timezone.utc)
        if end_value.tzinfo is None:
            end_value = end_value.replace(tzinfo=timezone.utc)
        if start_value >= end_value:
            blocks.append("invalid_validity_window")
    except ValueError:
        blocks.append("invalid_validity_window")
    payload = {
        "schema_version": ELIGIBILITY_SCHEMA,
        "eligibility_id": "",
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "freeze_id": freeze_raw.get("freeze_id", ""),
        "freeze_sha256": _file_sha256(freeze),
        "data_policy_id": policy_raw.get("policy_id", ""),
        "equivalence_audit_id": equivalence_raw.get("audit_id", ""),
        "ai_audit_id": ai_raw.get("audit_id", ""),
        "trial_census_id": trial_raw.get(
            "run_id",
            trial_raw.get("trial_census_id", trial_raw.get("source_evidence_id", "")),
        ),
        "release_sha256": release_raw.get("release_sha256", ""),
        "lifecycle_status": "personal_paper",
        "evidence_class": "automated",
        "allowed": not blocks,
        "hard_blocks": list(dict.fromkeys(blocks)),
        "valid_from": valid_from,
        "valid_until": valid_until,
        "generation_mode": "automatic",
        "created_at": _now(),
    }
    identity = {
        key: value for key, value in payload.items() if key not in {"eligibility_id", "created_at"}
    }
    payload["eligibility_id"] = sha256_json(identity)[:20]
    return payload


def persist_automated_eligibility(eligibility: dict[str, Any], root: Path) -> Path:
    return _persist(
        eligibility,
        root,
        "forward_eligibility",
        {
            key: value
            for key, value in eligibility.items()
            if key not in {"eligibility_id", "created_at"}
        },
    )


def build_technical_evidence_set(
    *,
    root: Path,
    data_policy: Path,
    equivalence_audit: Path,
    ai_audit: Path,
    trial_census: Path,
    freeze: Path,
    eligibility: Path,
    release_manifest: Path,
    candidate_report: Path | None = None,
    trial_matrix: Path | None = None,
) -> Path:
    eligibility_raw = _read_json(eligibility)
    files = {
        "data_policy": data_policy,
        "equivalence_audit": equivalence_audit,
        "ai_audit": ai_audit,
        "trial_census": trial_census,
        "freeze": freeze,
        "eligibility": eligibility,
        "release_manifest": release_manifest,
    }
    if trial_matrix is not None:
        files["trial_matrix"] = trial_matrix
    if candidate_report is not None:
        files["candidate_report"] = candidate_report
    payload = {
        "schema_version": EVIDENCE_SET_SCHEMA,
        "evidence_set_id": "",
        "status": "PASS" if eligibility_raw.get("allowed") else "BLOCK",
        "strategy_id": eligibility_raw.get("strategy_id", ""),
        "strategy_version": eligibility_raw.get("strategy_version", ""),
        "evidence_class": "automated",
        "artifacts": {
            name: {"path": str(path.resolve()), "sha256": _file_sha256(path)}
            for name, path in files.items()
        },
        "hard_blocks": list(eligibility_raw.get("hard_blocks", [])),
        "generation_mode": "automatic",
        "created_at": _now(),
    }
    identity = {
        key: value for key, value in payload.items() if key not in {"evidence_set_id", "created_at"}
    }
    payload["evidence_set_id"] = sha256_json(identity)[:20]
    return _persist(
        payload,
        root,
        "technical_evidence_set",
        {
            key: value
            for key, value in payload.items()
            if key not in {"evidence_set_id", "created_at"}
        },
    )


def load_technical_evidence_set(path: Path) -> tuple[dict[str, Any], dict[str, Path]]:
    """Load and verify the immutable evidence set used by automated runners."""
    evidence_path = path.expanduser().resolve()
    if not evidence_path.is_file():
        raise FileNotFoundError(f"technical evidence set not found: {evidence_path}")
    evidence = _read_json(evidence_path)
    if evidence.get("schema_version") != EVIDENCE_SET_SCHEMA:
        raise ValueError("unsupported technical evidence set schema")
    artifacts = evidence.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("technical evidence set artifacts are missing")
    required = {
        "candidate_report",
        "data_policy",
        "equivalence_audit",
        "ai_audit",
        "trial_census",
        "trial_matrix",
        "freeze",
        "eligibility",
        "release_manifest",
    }
    missing = sorted(required - set(artifacts))
    if missing:
        raise ValueError(f"technical evidence set is missing artifacts: {missing}")
    resolved: dict[str, Path] = {}
    for name in required:
        item = artifacts[name]
        if not isinstance(item, dict):
            raise ValueError(f"technical evidence artifact is malformed: {name}")
        artifact = Path(str(item.get("path", ""))).expanduser()
        if not artifact.is_absolute():
            artifact = (evidence_path.parent / artifact).resolve()
        if not artifact.exists():
            raise FileNotFoundError(f"technical evidence artifact not found: {name}: {artifact}")
        expected = str(item.get("sha256", ""))
        actual = _file_sha256(artifact)
        if not expected or expected != actual:
            raise ValueError(f"technical evidence artifact hash mismatch: {name}")
        if "latest" in artifact.parts:
            raise ValueError(f"latest is not allowed in technical evidence input: {name}")
        resolved[name] = artifact
    if evidence.get("status") != "PASS":
        raise ValueError(f"technical evidence set is blocked: {evidence.get('hard_blocks', [])}")
    eligibility_raw = _read_json(resolved["eligibility"])
    freeze_raw = _read_json(resolved["freeze"])
    equiv_raw = _read_json(resolved["equivalence_audit"])
    ai_raw = _read_json(resolved["ai_audit"])
    candidate_raw = _read_json(resolved["candidate_report"])
    policy_raw = _read_json(resolved["data_policy"])
    trial_raw = _read_json(resolved["trial_census"])
    release_raw = _read_json(resolved["release_manifest"])
    ev_sid = evidence.get("strategy_id", "")
    ev_ver = evidence.get("strategy_version", "")
    for label, record in (
        ("eligibility", eligibility_raw),
        ("freeze", freeze_raw),
        ("equivalence_audit", equiv_raw),
    ):
        if record.get("strategy_id") != ev_sid or record.get("strategy_version") != ev_ver:
            raise ValueError(f"technical evidence cross-strategy identity mismatch: {label}")
    ai_hashes = ai_raw.get("input_hashes")
    if not isinstance(ai_hashes, dict):
        raise ValueError("technical evidence ai_audit missing input_hashes")
    expected_ai_hashes = {
        "candidate_report": sha256_json(candidate_raw),
        "data_policy": sha256_json(policy_raw),
        "trial_census": sha256_json(trial_raw),
        "release_manifest": sha256_json(release_raw),
        "trial_matrix": _file_sha256(resolved["trial_matrix"]),
    }
    for key, expected_hash in expected_ai_hashes.items():
        if ai_hashes.get(key) != expected_hash:
            raise ValueError(f"technical evidence ai_audit input_hashes mismatch: {key}")
    if (
        freeze_raw.get("baseline_binding") != "decision_trial_v1"
        or freeze_raw.get("technical_status") != "PASS"
        or freeze_raw.get("hard_blocks")
        or eligibility_raw.get("allowed") is not True
        or eligibility_raw.get("freeze_sha256") != _file_sha256(resolved["freeze"])
        or freeze_raw.get("trial_matrix_sha256") != expected_ai_hashes["trial_matrix"]
        or freeze_raw.get("trial_census_sha256") != _file_sha256(resolved["trial_census"])
    ):
        raise ValueError("technical evidence baseline binding missing or inconsistent")
    return evidence, resolved


__all__ = [
    "AI_AUDIT_SCHEMA",
    "DATA_POLICY_SCHEMA",
    "ELIGIBILITY_SCHEMA",
    "EQUIVALENCE_SCHEMA",
    "EVIDENCE_SET_SCHEMA",
    "FREEZE_SCHEMA",
    "build_ai_audit",
    "build_automated_eligibility",
    "build_automated_freeze",
    "build_data_technical_policy",
    "build_equivalence_audit",
    "build_technical_evidence_set",
    "load_technical_evidence_set",
    "persist_ai_audit",
    "persist_automated_eligibility",
    "persist_automated_freeze",
    "persist_data_technical_policy",
    "persist_equivalence_audit",
]
