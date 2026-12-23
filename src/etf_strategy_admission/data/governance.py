"""Fail-closed data governance signoff artifacts.

The builder binds explicit human data/quality attestations to an already
verified immutable ETF bundle. It does not infer licensing, PIT correctness,
or authorization from the data itself.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ..artifacts import sha256_file, sha256_json, write_json
from ..core.io import load_strict_json
from .bundle import verify_bundle_manifest


@dataclass(frozen=True)
class DataGovernanceSignoff:
    signoff_id: str
    bundle_id: str
    bundle_manifest_sha256: str
    source_provider: str
    source_version: str
    data_approver: str
    quality_approver: str
    authorization_reference: str
    pit_statement: str
    purpose: str
    effective_at: str
    created_at: datetime
    rule_version: str = "etf_data_governance_rules_v1"
    schema_version: str = "etf_data_governance_signoff/1.0"
    status: str = "SIGNED"

    def payload(self) -> dict[str, Any]:
        return asdict(self)


def build_data_governance_signoff(
    bundle_root: Path,
    *,
    data_approver: str,
    quality_approver: str,
    authorization_reference: str,
    pit_statement: str,
    purpose: str,
    effective_at: str,
    manifest: Path | None = None,
) -> DataGovernanceSignoff:
    """Validate a bundle and package explicit governance attestations."""
    manifest_path = manifest or (bundle_root / "bundle_manifest.yaml")
    receipt = verify_bundle_manifest(bundle_root, manifest_path)
    if receipt["status"] != "PASS":
        raise ValueError(f"bundle governance preconditions failed: {receipt['issues']}")
    values = {
        "data_approver": data_approver,
        "quality_approver": quality_approver,
        "authorization_reference": authorization_reference,
        "pit_statement": pit_statement,
        "purpose": purpose,
        "effective_at": effective_at,
    }
    missing = [name for name, value in values.items() if not str(value).strip()]
    if missing:
        raise ValueError(f"governance signoff fields are required: {missing}")
    if authorization_reference.strip().lower() == "pending":
        raise ValueError("authorization_reference cannot be pending")
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    identity = {
        "bundle_id": str(raw.get("bundle_id", "")),
        "bundle_manifest_sha256": sha256_file(manifest_path),
        "source_provider": str(raw.get("source_provider", "")),
        "source_version": str(raw.get("source_version", "")),
        **values,
        "rule_version": "etf_data_governance_rules_v1",
        "schema_version": "etf_data_governance_signoff/1.0",
        "status": "SIGNED",
    }
    return DataGovernanceSignoff(
        signoff_id=sha256_json(identity)[:20],
        bundle_id=identity["bundle_id"],
        bundle_manifest_sha256=identity["bundle_manifest_sha256"],
        source_provider=identity["source_provider"],
        source_version=identity["source_version"],
        data_approver=data_approver,
        quality_approver=quality_approver,
        authorization_reference=authorization_reference,
        pit_statement=pit_statement,
        purpose=purpose,
        effective_at=effective_at,
        created_at=datetime.now(timezone.utc),
    )


def persist_data_governance_signoff(record: DataGovernanceSignoff, root: Path) -> Path:
    """Persist one signoff immutably and idempotently."""
    path = root / f"signoff_id={record.signoff_id}" / "data_governance_signoff.json"
    payload = record.payload()
    if path.exists():
        existing = load_strict_json(path)
        comparable_existing = {key: value for key, value in existing.items() if key != "created_at"}
        comparable_payload = {key: value for key, value in payload.items() if key != "created_at"}
        if sha256_json(comparable_existing) != sha256_json(comparable_payload):
            raise FileExistsError(f"data governance signoff hash conflict: {path}")
        return path
    write_json(path, payload)
    return path
