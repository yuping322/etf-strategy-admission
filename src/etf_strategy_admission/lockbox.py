"""Fail-closed lockbox approval artifacts.

Lockbox is a governance boundary, not a statistical calculation.  This
module only packages a human approval after validating that the referenced
immutable run is eligible; it never changes a Card or Decision.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .artifacts import sha256_file, sha256_json, write_json
from .core.io import read_table
from .primitives import ensure_relative_path, load_strict_json

LOCKBOX_RULE_VERSION = "etf_lockbox_rules_v1"
LOCKBOX_SCHEMA_VERSION = "etf_lockbox/1.0"


@dataclass(frozen=True)
class LockboxRecord:
    lockbox_id: str
    strategy_id: str
    strategy_version: str
    decision_run_id: str
    decision_sha256: str
    run_manifest_sha256: str
    data_snapshot_sha256: str
    strategy_artifact_hashes: dict[str, str]
    lockbox_end: str
    approver: str
    reason: str
    created_at: datetime
    rule_version: str = LOCKBOX_RULE_VERSION
    schema_version: str = LOCKBOX_SCHEMA_VERSION

    def payload(self) -> dict[str, Any]:
        return asdict(self)


def _strategy_artifact_paths(run_root: Path, strategy_id: str) -> dict[str, Path]:
    strategy_root = run_root / "strategies" / strategy_id
    return {
        "runtime_spec": strategy_root / "runtime_spec.json",
        "profile": strategy_root / "profile_snapshot.json",
        "daily_pnl": strategy_root / "daily_portfolio_pnl.parquet",
        "decision_table": run_root / "decision_table.csv",
    }


def _verify_run_manifest_and_status(
    run_root: Path,
    manifest_path: Path,
    *,
    required_artifacts: tuple[str, ...] = (),
) -> list[str]:
    """Validate run_status == 'COMPLETE' and verify manifest.json artifact hashes."""
    issues: list[str] = []
    try:
        manifest = load_strict_json(manifest_path)
    except (OSError, ValueError, json.JSONDecodeError):
        return ["manifest_invalid"]
    if not isinstance(manifest, dict):
        return ["manifest_invalid"]

    manifest_run_status = manifest.get("run_status")
    run_status_path = run_root / "run_status.json"
    file_run_status: str | None = None
    if run_status_path.exists():
        try:
            rs_raw = load_strict_json(run_status_path)
            if isinstance(rs_raw, dict):
                file_run_status = str(rs_raw.get("status", ""))
                if rs_raw.get("errors"):
                    issues.append("run_status_has_errors")
            else:
                issues.append("run_status_invalid")
        except (OSError, ValueError, json.JSONDecodeError):
            issues.append("run_status_invalid")

    if manifest_run_status is not None and str(manifest_run_status) != "COMPLETE":
        issues.append("run_status_not_complete")
    elif file_run_status is not None and file_run_status != "COMPLETE":
        issues.append("run_status_not_complete")
    elif manifest_run_status is None and file_run_status is None:
        issues.append("run_status_not_complete")

    manifest_artifacts = manifest.get("artifacts")
    if not isinstance(manifest_artifacts, dict) or not manifest_artifacts:
        issues.append("manifest_artifacts_missing")
        return issues

    run_root_resolved = run_root.resolve()
    for rel_path, expected_sha in sorted(manifest_artifacts.items()):
        if not isinstance(rel_path, str) or not rel_path.strip():
            issues.append("manifest_artifact_path_invalid")
            continue
        try:
            target = ensure_relative_path(run_root_resolved, rel_path)
        except ValueError:
            issues.append(f"manifest_artifact_path_escape:{rel_path}")
            continue
        if not target.is_file():
            issues.append(f"manifest_artifact_missing:{rel_path}")
            continue
        if not isinstance(expected_sha, str) or not expected_sha:
            issues.append(f"manifest_artifact_hash_missing:{rel_path}")
            continue
        if sha256_file(target) != expected_sha:
            issues.append(f"manifest_artifact_hash_mismatch:{rel_path}")

    for req_rel in required_artifacts:
        if req_rel not in manifest_artifacts:
            issues.append(f"manifest_missing_required_artifact:{req_rel}")

    return issues


def build_lockbox_from_run(
    run_root: Path,
    *,
    strategy_id: str,
    strategy_version: str,
    approver: str,
    reason: str,
    lockbox_end: str | None = None,
) -> LockboxRecord:
    """Validate a completed run and create a lockbox approval payload."""
    manifest_path = run_root / "manifest.json"
    result_path = run_root / "decision_table.csv"
    config_path = run_root / "config_snapshot.json"
    data_snapshot_path = run_root / "data_snapshot.json"
    if (
        not manifest_path.exists()
        or not result_path.exists()
        or not config_path.exists()
        or not data_snapshot_path.exists()
    ):
        raise FileNotFoundError(
            "run must contain manifest.json, decision_table.csv, config_snapshot.json "
            "and data_snapshot.json"
        )
    decisions = read_table(result_path)
    selected = decisions[
        (decisions["strategy_id"].astype(str) == strategy_id)
        & (decisions["strategy_version"].astype(str) == strategy_version)
    ]
    if len(selected) != 1:
        raise ValueError("run must contain exactly one matching decision row")
    row = selected.iloc[0]
    blockers: list[str] = []
    if str(row.get("admission_decision", "")) != "Promote":
        blockers.append("decision_not_promote")
    if str(row.get("equivalence_status", "")) != "verified":
        blockers.append("equivalence_not_verified")
    hard_blocks = str(row.get("hard_block_codes", ""))
    if hard_blocks and hard_blocks.lower() != "nan":
        blockers.append("hard_blocks_present")

    required_manifest_artifacts = (
        "decision_table.csv",
        "config_snapshot.json",
        "data_snapshot.json",
        f"strategies/{strategy_id}/runtime_spec.json",
        f"strategies/{strategy_id}/profile_snapshot.json",
        f"strategies/{strategy_id}/daily_portfolio_pnl.parquet",
    )
    blockers.extend(
        _verify_run_manifest_and_status(
            run_root,
            manifest_path,
            required_artifacts=required_manifest_artifacts,
        )
    )

    if blockers:
        raise ValueError(f"lockbox preconditions failed: {','.join(dict.fromkeys(blockers))}")
    if not approver.strip() or not reason.strip():
        raise ValueError("approver and reason are required")
    config = load_strict_json(config_path)
    load_strict_json(data_snapshot_path)
    end_date = lockbox_end or str(config.get("end", ""))
    if not end_date:
        raise ValueError("lockbox end date is required")
    artifact_paths = _strategy_artifact_paths(run_root, strategy_id)
    missing = [name for name, path in artifact_paths.items() if not path.exists()]
    if missing:
        raise FileNotFoundError(f"run is missing lockbox artifacts: {missing}")
    hashes = {name: sha256_file(path) for name, path in artifact_paths.items()}
    decision_sha = sha256_file(result_path)
    run_manifest_sha = sha256_file(manifest_path)
    data_snapshot_sha = sha256_file(data_snapshot_path)
    identity = {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "decision_run_id": run_root.name,
        "decision_sha256": decision_sha,
        "run_manifest_sha256": run_manifest_sha,
        "data_snapshot_sha256": data_snapshot_sha,
        "strategy_artifact_hashes": hashes,
        "lockbox_end": end_date,
        "approver": approver,
        "reason": reason,
        "rule_version": LOCKBOX_RULE_VERSION,
        "schema_version": LOCKBOX_SCHEMA_VERSION,
    }
    lockbox_id = sha256_json(identity)[:20]
    return LockboxRecord(
        lockbox_id=lockbox_id,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        decision_run_id=run_root.name,
        decision_sha256=decision_sha,
        run_manifest_sha256=run_manifest_sha,
        data_snapshot_sha256=data_snapshot_sha,
        strategy_artifact_hashes=hashes,
        lockbox_end=end_date,
        approver=approver,
        reason=reason,
        created_at=datetime.now(timezone.utc),
    )


def persist_lockbox(record: LockboxRecord, root: Path) -> Path:
    """Persist one lockbox approval immutably and idempotently."""
    path = root / f"lockbox_id={record.lockbox_id}" / "lockbox.json"
    payload = record.payload()
    if path.exists():
        existing = load_strict_json(path)
        comparable_existing = {key: value for key, value in existing.items() if key != "created_at"}
        comparable_payload = {key: value for key, value in payload.items() if key != "created_at"}
        if sha256_json(comparable_existing) != sha256_json(comparable_payload):
            raise FileExistsError(f"lockbox hash conflict: {path}")
        return path
    write_json(path, payload)
    return path


def verify_lockbox(lockbox_path: Path, run_root: Path) -> dict[str, Any]:
    """Verify a persisted lockbox approval against its referenced immutable run."""
    issues: list[str] = []
    if not lockbox_path.is_file():
        return {
            "status": "BLOCK",
            "lockbox_id": "",
            "strategy_id": "",
            "strategy_version": "",
            "decision_run_id": "",
            "issues": ["lockbox_file_missing"],
        }
    try:
        raw = load_strict_json(lockbox_path)
    except (OSError, ValueError, json.JSONDecodeError):
        return {
            "status": "BLOCK",
            "lockbox_id": "",
            "strategy_id": "",
            "strategy_version": "",
            "decision_run_id": "",
            "issues": ["lockbox_json_invalid"],
        }
    if not isinstance(raw, dict):
        return {
            "status": "BLOCK",
            "lockbox_id": "",
            "strategy_id": "",
            "strategy_version": "",
            "decision_run_id": "",
            "issues": ["lockbox_json_invalid"],
        }

    lockbox_id = str(raw.get("lockbox_id", ""))
    strategy_id = str(raw.get("strategy_id", ""))
    strategy_version = str(raw.get("strategy_version", ""))
    decision_run_id = str(raw.get("decision_run_id", ""))

    if raw.get("schema_version") != LOCKBOX_SCHEMA_VERSION:
        issues.append("unsupported_lockbox_schema")
    if raw.get("rule_version") != LOCKBOX_RULE_VERSION:
        issues.append("unsupported_lockbox_rule_version")
    if not strategy_id or not strategy_version:
        issues.append("lockbox_strategy_identity_missing")
    if not str(raw.get("approver", "")).strip() or not str(raw.get("reason", "")).strip():
        issues.append("lockbox_approver_or_reason_missing")

    identity = {
        "strategy_id": raw.get("strategy_id"),
        "strategy_version": raw.get("strategy_version"),
        "decision_run_id": raw.get("decision_run_id"),
        "decision_sha256": raw.get("decision_sha256"),
        "run_manifest_sha256": raw.get("run_manifest_sha256"),
        "data_snapshot_sha256": raw.get("data_snapshot_sha256"),
        "strategy_artifact_hashes": raw.get("strategy_artifact_hashes"),
        "lockbox_end": raw.get("lockbox_end"),
        "approver": raw.get("approver"),
        "reason": raw.get("reason"),
        "rule_version": raw.get("rule_version"),
        "schema_version": raw.get("schema_version"),
    }
    try:
        expected_lockbox_id = sha256_json(identity)[:20]
    except (TypeError, ValueError):
        expected_lockbox_id = ""
    if not lockbox_id or lockbox_id != expected_lockbox_id:
        issues.append("lockbox_id_mismatch")

    if not run_root.is_dir():
        issues.append("run_root_missing")
    else:
        if decision_run_id and run_root.name != decision_run_id:
            issues.append("decision_run_id_mismatch")
        manifest_path = run_root / "manifest.json"
        result_path = run_root / "decision_table.csv"
        data_snapshot_path = run_root / "data_snapshot.json"
        if not manifest_path.is_file():
            issues.append("run_manifest_missing")
        else:
            if sha256_file(manifest_path) != raw.get("run_manifest_sha256"):
                issues.append("run_manifest_sha256_mismatch")
            required_manifest_artifacts = (
                "decision_table.csv",
                "config_snapshot.json",
                "data_snapshot.json",
                f"strategies/{strategy_id}/runtime_spec.json",
                f"strategies/{strategy_id}/profile_snapshot.json",
                f"strategies/{strategy_id}/daily_portfolio_pnl.parquet",
            )
            issues.extend(
                _verify_run_manifest_and_status(
                    run_root,
                    manifest_path,
                    required_artifacts=required_manifest_artifacts,
                )
            )
        if not result_path.is_file():
            issues.append("decision_table_missing")
        else:
            if sha256_file(result_path) != raw.get("decision_sha256"):
                issues.append("decision_sha256_mismatch")
            try:
                decisions = read_table(result_path)
                selected = decisions[
                    (decisions["strategy_id"].astype(str) == strategy_id)
                    & (decisions["strategy_version"].astype(str) == strategy_version)
                ]
                if len(selected) != 1:
                    issues.append("decision_row_mismatch")
                else:
                    row = selected.iloc[0]
                    if str(row.get("admission_decision", "")) != "Promote":
                        issues.append("decision_not_promote")
                    if str(row.get("equivalence_status", "")) != "verified":
                        issues.append("equivalence_not_verified")
                    hard_blocks = str(row.get("hard_block_codes", ""))
                    if hard_blocks and hard_blocks.lower() != "nan":
                        issues.append("hard_blocks_present")
            except Exception:
                issues.append("decision_table_unreadable")
        if not data_snapshot_path.is_file():
            issues.append("data_snapshot_missing")
        elif sha256_file(data_snapshot_path) != raw.get("data_snapshot_sha256"):
            issues.append("data_snapshot_sha256_mismatch")

        declared_hashes = raw.get("strategy_artifact_hashes")
        artifact_paths = _strategy_artifact_paths(run_root, strategy_id)
        if not isinstance(declared_hashes, dict):
            issues.append("strategy_artifact_hashes_missing")
        else:
            for name, path in artifact_paths.items():
                expected_hash = declared_hashes.get(name)
                if not isinstance(expected_hash, str) or not expected_hash:
                    issues.append(f"strategy_artifact_hash_missing:{name}")
                elif not path.is_file():
                    issues.append(f"strategy_artifact_missing:{name}")
                elif sha256_file(path) != expected_hash:
                    issues.append(f"strategy_artifact_hash_mismatch:{name}")

    deduped = list(dict.fromkeys(issues))
    return {
        "status": "PASS" if not deduped else "BLOCK",
        "lockbox_id": lockbox_id,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "decision_run_id": decision_run_id,
        "issues": deduped,
    }


__all__ = [
    "LOCKBOX_RULE_VERSION",
    "LOCKBOX_SCHEMA_VERSION",
    "LockboxRecord",
    "build_lockbox_from_run",
    "persist_lockbox",
    "verify_lockbox",
]
