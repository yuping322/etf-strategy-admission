"""Immutable evaluation freeze and lifecycle approval boundary."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .artifacts import sha256_json, write_json
from .core.io import _reject_json_constant
from .lifecycle import ApprovalRecord


@dataclass(frozen=True)
class EvaluationFreezeRecord:
    freeze_id: str
    run_id: str
    strategy_id: str
    strategy_version: str
    card_sha256: str
    profile_sha256: str
    rule_set_id: str
    rule_set_sha256: str
    metrics_version: str
    period_spec: dict[str, Any]
    dependency_lock_sha256: str
    data_snapshot_sha256: str
    created_at: datetime
    base_portfolio: dict[str, str] | None = None
    schema_version: str = "evaluation_freeze/1.0"

    def payload(self) -> dict[str, Any]:
        return asdict(self)


def build_evaluation_freeze(
    *,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    card_sha256: str,
    profile_sha256: str,
    rule_set_id: str,
    rule_set_sha256: str,
    metrics_version: str,
    period_spec: dict[str, Any],
    dependency_lock_sha256: str,
    data_snapshot_sha256: str,
    base_portfolio: dict[str, str] | None = None,
) -> EvaluationFreezeRecord:
    identity = {
        "run_id": run_id,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "card_sha256": card_sha256,
        "profile_sha256": profile_sha256,
        "rule_set_id": rule_set_id,
        "rule_set_sha256": rule_set_sha256,
        "metrics_version": metrics_version,
        "period_spec": period_spec,
        "dependency_lock_sha256": dependency_lock_sha256,
        "data_snapshot_sha256": data_snapshot_sha256,
        "base_portfolio": base_portfolio,
    }
    return EvaluationFreezeRecord(
        freeze_id=sha256_json(identity)[:24],
        run_id=run_id,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        card_sha256=card_sha256,
        profile_sha256=profile_sha256,
        rule_set_id=rule_set_id,
        rule_set_sha256=rule_set_sha256,
        metrics_version=metrics_version,
        period_spec=period_spec,
        dependency_lock_sha256=dependency_lock_sha256,
        data_snapshot_sha256=data_snapshot_sha256,
        base_portfolio=base_portfolio,
        created_at=datetime.now(timezone.utc),
    )


def persist_evaluation_freeze(record: EvaluationFreezeRecord, root: Path) -> Path:
    path = root / f"freeze_id={record.freeze_id}" / "evaluation_freeze_record.json"
    if path.exists():
        existing = path.read_text(encoding="utf-8")
        existing_payload = json.loads(existing, parse_constant=_reject_json_constant)
        comparable_existing = {
            key: value for key, value in existing_payload.items() if key != "created_at"
        }
        comparable_record = {
            key: value for key, value in record.payload().items() if key != "created_at"
        }
        if sha256_json(comparable_existing) != sha256_json(comparable_record):
            raise FileExistsError(f"evaluation freeze hash conflict: {path}")
        return path
    write_json(path, record.payload())
    return path


def validate_lifecycle_approval(
    *,
    decision: str,
    approval: ApprovalRecord | None,
    recommended_max_allocation: float,
    requested_allocation: float,
) -> tuple[bool, tuple[str, ...]]:
    """Activation guard: Promote is advisory and approval is mandatory."""
    reasons: list[str] = []
    if decision != "Promote":
        reasons.append(f"decision_{decision.lower()}")
    if approval is None:
        reasons.append("lifecycle_approval_missing")
    if requested_allocation < 0 or requested_allocation > recommended_max_allocation + 1e-12:
        reasons.append("allocation_exceeds_recommendation")
    return not reasons, tuple(reasons)
