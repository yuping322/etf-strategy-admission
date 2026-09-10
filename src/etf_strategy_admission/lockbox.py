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

import pandas as pd

from .artifacts import sha256_file, sha256_json, write_json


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
    rule_version: str = "etf_lockbox_rules_v1"
    schema_version: str = "etf_lockbox/1.0"

    def payload(self) -> dict[str, Any]:
        return asdict(self)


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
    decisions = pd.read_csv(result_path)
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
    if blockers:
        raise ValueError(f"lockbox preconditions failed: {','.join(blockers)}")
    if not approver.strip() or not reason.strip():
        raise ValueError("approver and reason are required")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    end_date = lockbox_end or str(config.get("end", ""))
    if not end_date:
        raise ValueError("lockbox end date is required")
    strategy_root = run_root / "strategies" / strategy_id
    artifact_paths = {
        "runtime_spec": strategy_root / "runtime_spec.json",
        "profile": strategy_root / "profile_snapshot.json",
        "daily_pnl": strategy_root / "daily_portfolio_pnl.parquet",
        "decision_table": result_path,
    }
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
        "rule_version": "etf_lockbox_rules_v1",
        "schema_version": "etf_lockbox/1.0",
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
        existing = json.loads(path.read_text(encoding="utf-8"))
        comparable_existing = {key: value for key, value in existing.items() if key != "created_at"}
        comparable_payload = {key: value for key, value in payload.items() if key != "created_at"}
        if sha256_json(comparable_existing) != sha256_json(comparable_payload):
            raise FileExistsError(f"lockbox hash conflict: {path}")
        return path
    write_json(path, payload)
    return path
