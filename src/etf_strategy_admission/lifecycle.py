"""Versioned lifecycle and activation contracts for ETF strategies.

The lifecycle is intentionally separate from the statistical decision.  A
review may recommend ``Promote`` or ``Degrade`` but it never mutates the
strategy state.  A signed/recorded approval is required for every transition.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .artifacts import sha256_json, write_json
from .primitives import load_strict_json, require_finite_float

LIFECYCLE_STATES = frozenset(
    {
        "draft",
        "registered",
        "import_validation",
        "admission_validated",
        "paper",
        "shadow",
        "small_live",
        "scale",
        "degrade",
        "retired",
        "rejected",
    }
)

_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"registered", "rejected"}),
    "registered": frozenset({"import_validation", "rejected"}),
    "import_validation": frozenset({"admission_validated", "rejected"}),
    "admission_validated": frozenset({"paper", "rejected"}),
    "paper": frozenset({"shadow", "degrade", "retired"}),
    "shadow": frozenset({"small_live", "degrade", "retired"}),
    "small_live": frozenset({"scale", "degrade", "retired"}),
    "scale": frozenset({"degrade", "retired"}),
    "degrade": frozenset({"paper", "shadow", "retired"}),
    "rejected": frozenset(),
    "retired": frozenset(),
}


@dataclass(frozen=True)
class ApprovalRecord:
    """Human/system approval evidence for one lifecycle transition."""

    approval_id: str
    strategy_id: str
    strategy_version: str
    from_status: str
    to_status: str
    decision_run_id: str
    decision_sha256: str
    approver: str
    reason: str
    effective_from: datetime
    created_at: datetime
    rule_version: str = "etf_lifecycle_rules_v1"
    expires_at: datetime | None = None
    deferral_deadline: date | None = None

    def payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ActivationPlan:
    strategy_id: str
    strategy_version: str
    lifecycle_status: str
    desired_allocation: float
    allowed: bool
    hard_blocks: tuple[str, ...]
    reason_codes: tuple[str, ...]
    policy_version: str
    recommended_max_allocation: float | None = None


def persist_activation_plan(plan: ActivationPlan, root: Path) -> Path:
    """Persist a deterministic activation plan without mutating lifecycle state."""
    payload = asdict(plan)
    plan_id = sha256_json(payload)[:20]
    path = root / f"activation_plan_id={plan_id}" / "activation_plan.json"
    if path.exists():
        existing = load_strict_json(path)
        if sha256_json(existing) != sha256_json(payload):
            raise FileExistsError(f"activation plan hash conflict: {path}")
        return path
    write_json(path, payload)
    return path


def validate_transition(from_status: str, to_status: str) -> None:
    if from_status not in LIFECYCLE_STATES or to_status not in LIFECYCLE_STATES:
        raise ValueError("unknown lifecycle status")
    if to_status not in _TRANSITIONS[from_status]:
        raise ValueError(f"illegal lifecycle transition: {from_status} -> {to_status}")


def create_approval(
    *,
    strategy_id: str,
    strategy_version: str,
    from_status: str,
    to_status: str,
    decision_run_id: str,
    decision_sha256: str,
    approver: str,
    reason: str,
    effective_from: datetime,
    rule_version: str = "etf_lifecycle_rules_v1",
    expires_at: datetime | None = None,
    deferral_deadline: date | None = None,
) -> ApprovalRecord:
    validate_transition(from_status, to_status)
    if not approver.strip():
        raise ValueError("approver is required")
    if not reason.strip():
        raise ValueError("approval reason is required")
    if expires_at is not None and _normalize_dt(expires_at) <= _normalize_dt(effective_from):
        raise ValueError("expires_at must be strictly after effective_from")
    created_at = datetime.now(timezone.utc)
    id_payload: dict[str, Any] = {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "from_status": from_status,
        "to_status": to_status,
        "decision_run_id": decision_run_id,
        "decision_sha256": decision_sha256,
        "approver": approver,
        "reason": reason,
        "effective_from": effective_from.isoformat(),
        "rule_version": rule_version,
    }
    if expires_at is not None:
        id_payload["expires_at"] = expires_at.isoformat()
    if deferral_deadline is not None:
        id_payload["deferral_deadline"] = deferral_deadline.isoformat()
    approval_id = sha256_json(id_payload)[:20]
    return ApprovalRecord(
        approval_id=approval_id,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        from_status=from_status,
        to_status=to_status,
        decision_run_id=decision_run_id,
        decision_sha256=decision_sha256,
        approver=approver,
        reason=reason,
        effective_from=effective_from,
        created_at=created_at,
        rule_version=rule_version,
        expires_at=expires_at,
        deferral_deadline=deferral_deadline,
    )


def persist_approval(record: ApprovalRecord, root: Path) -> Path:
    """Persist an approval immutably; identical records are idempotent."""
    path = root / f"approval_id={record.approval_id}" / "approval.json"
    payload = record.payload()
    if path.exists():
        existing = load_strict_json(path)
        comparable_existing = {key: value for key, value in existing.items() if key != "created_at"}
        comparable_payload = {key: value for key, value in payload.items() if key != "created_at"}
        if sha256_json(comparable_existing) != sha256_json(comparable_payload):
            raise FileExistsError(f"approval hash conflict: {path}")
        return path
    write_json(path, payload)
    return path


def _normalize_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def build_activation_plan(
    *,
    strategy_id: str,
    strategy_version: str,
    lifecycle_status: str,
    desired_allocation: float,
    decision: str,
    hard_blocks: list[str] | tuple[str, ...] = (),
    health_status: str = "PASS",
    policy_version: str = "etf_activation_policy_v1",
    recommended_max_allocation: float | None = None,
    approval: ApprovalRecord | None = None,
    as_of: datetime | None = None,
    has_open_threshold_deferral: bool = False,
) -> ActivationPlan:
    """Build a fail-closed activation plan without changing lifecycle state."""
    blocks = list(hard_blocks)
    reasons: list[str] = []
    if lifecycle_status not in {"paper", "shadow", "small_live", "scale"}:
        blocks.append("lifecycle_not_activated")
    if decision != "Promote":
        blocks.append(f"decision_{decision.lower()}")
    if decision == "Promote" and approval is None:
        blocks.append("lifecycle_approval_missing")
    if approval is not None:
        if approval.strategy_id != strategy_id or approval.strategy_version != strategy_version:
            blocks.append("lifecycle_approval_identity_mismatch")
        if approval.to_status != lifecycle_status:
            blocks.append("lifecycle_approval_status_mismatch")
        check_time = as_of if as_of is not None else datetime.now(timezone.utc)
        if _normalize_dt(check_time) < _normalize_dt(approval.effective_from):
            blocks.append("APPROVAL_NOT_YET_EFFECTIVE")
        if approval.expires_at is not None and _normalize_dt(check_time) > _normalize_dt(
            approval.expires_at
        ):
            blocks.append("APPROVAL_EXPIRED")
        if (
            has_open_threshold_deferral
            and approval.deferral_deadline is not None
            and check_time.date() > approval.deferral_deadline
        ):
            blocks.append("DEFERRAL_OVERDUE")
    if health_status != "PASS":
        blocks.append("health_not_pass")

    desired_val: float | None = None
    try:
        parsed_desired = require_finite_float(desired_allocation, "desired_allocation")
        if 0.0 <= parsed_desired <= 1.0:
            desired_val = parsed_desired
        else:
            blocks.append("allocation_out_of_range")
    except ValueError:
        blocks.append("allocation_out_of_range")

    safe_recommended_max: float | None = None
    if recommended_max_allocation is not None:
        try:
            parsed_rec = require_finite_float(
                recommended_max_allocation, "recommended_max_allocation"
            )
            if 0.0 <= parsed_rec <= 1.0:
                safe_recommended_max = parsed_rec
            else:
                blocks.append("recommended_max_allocation_invalid")
        except ValueError:
            blocks.append("recommended_max_allocation_invalid")
        if (
            safe_recommended_max is not None
            and desired_val is not None
            and desired_val > safe_recommended_max + 1e-12
        ):
            blocks.append("allocation_exceeds_recommendation")

    if not blocks:
        reasons.append("all_activation_gates_passed")
    return ActivationPlan(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        lifecycle_status=lifecycle_status,
        desired_allocation=float(desired_val) if (not blocks and desired_val is not None) else 0.0,
        allowed=not blocks,
        hard_blocks=tuple(dict.fromkeys(blocks)),
        reason_codes=tuple(reasons),
        policy_version=policy_version,
        recommended_max_allocation=safe_recommended_max,
    )
