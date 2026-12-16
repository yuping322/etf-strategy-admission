"""Upstream investment-platform AdmissionDecision adapter (F-07)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from ..lifecycle import LIFECYCLE_STATES

UPSTREAM_SCHEMA_VERSION = "investment_platform.admission_decision/1.0"
VALID_VERDICTS = frozenset({"Promote", "Hold", "Degrade", "Reject", "Block"})
LOCAL_TO_UPSTREAM_VERDICT: dict[str, str] = {
    "Promote": "Promote",
    "Watch": "Hold",
    "Hold": "Hold",
    "Degrade": "Degrade",
    "Reject": "Reject",
    "DataBlocked": "Block",
    "Block": "Block",
}


def to_upstream_admission_decision(
    *,
    strategy_id: str,
    strategy_version: str,
    verdict: str,
    lifecycle_status: str,
    decision_run_id: str,
    evidence_digests: Mapping[str, str],
    valid_until: datetime | str | None = None,
    conditions: list[str] | tuple[str, ...] = (),
    hard_blocks: list[str] | tuple[str, ...] = (),
    period_spec_digest: str = "",
    emitted_at: datetime | None = None,
) -> dict[str, Any]:
    """Convert local admission outcome into upstream investment-platform contract."""
    mapped_verdict = LOCAL_TO_UPSTREAM_VERDICT.get(verdict)
    if mapped_verdict is None or mapped_verdict not in VALID_VERDICTS:
        raise ValueError(f"unsupported upstream verdict: {verdict}")
    ts = emitted_at or datetime.now(timezone.utc)
    valid_until_str = (
        valid_until.isoformat()
        if isinstance(valid_until, datetime)
        else (str(valid_until) if valid_until else None)
    )
    digests = dict(evidence_digests)
    if period_spec_digest:
        digests["period_spec_sha256"] = period_spec_digest
    payload: dict[str, Any] = {
        "schema_version": UPSTREAM_SCHEMA_VERSION,
        "strategy_ref": {
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
        },
        "decision_run_id": decision_run_id,
        "verdict": mapped_verdict,
        "lifecycle_status": lifecycle_status,
        "evidence_digests": digests,
        "valid_until": valid_until_str,
        "conditions": list(conditions),
        "hard_blocks": list(hard_blocks),
        "emitted_at": ts.isoformat(),
    }
    validate_upstream_admission_decision(payload)
    return payload


def validate_upstream_admission_decision(payload: Mapping[str, Any]) -> None:
    """Validate an upstream AdmissionDecision payload against required schema fields."""
    if payload.get("schema_version") != UPSTREAM_SCHEMA_VERSION:
        raise ValueError("invalid upstream AdmissionDecision schema_version")
    ref = payload.get("strategy_ref")
    if (
        not isinstance(ref, Mapping)
        or not str(ref.get("strategy_id", "")).strip()
        or not str(ref.get("strategy_version", "")).strip()
    ):
        raise ValueError("strategy_ref must include non-empty strategy_id and strategy_version")
    if payload.get("verdict") not in VALID_VERDICTS:
        raise ValueError(f"invalid verdict: {payload.get('verdict')}")
    if not str(payload.get("decision_run_id", "")).strip():
        raise ValueError("decision_run_id is required")
    if payload.get("lifecycle_status") not in LIFECYCLE_STATES:
        raise ValueError(f"invalid lifecycle_status: {payload.get('lifecycle_status')}")
    digests = payload.get("evidence_digests")
    if not isinstance(digests, Mapping) or not digests:
        raise ValueError("evidence_digests must be a non-empty mapping")
    for k, v in digests.items():
        if not str(k).strip() or not isinstance(v, str) or not v.strip():
            raise ValueError(f"evidence_digests contains empty key or value: {k!r}")
    if not isinstance(payload.get("conditions"), list):
        raise ValueError("conditions must be a list")
    if not isinstance(payload.get("hard_blocks"), list):
        raise ValueError("hard_blocks must be a list")
    if payload.get("verdict") == "Promote" and payload["hard_blocks"]:
        raise ValueError("Promote verdict cannot carry non-empty hard_blocks")
