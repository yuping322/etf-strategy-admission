"""Backward-compatible facade for automated technical governance."""

from __future__ import annotations

from .governance.automated import (
    AI_AUDIT_SCHEMA,
    DATA_POLICY_SCHEMA,
    ELIGIBILITY_SCHEMA,
    EQUIVALENCE_SCHEMA,
    EVIDENCE_SET_SCHEMA,
    FREEZE_SCHEMA,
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
from .governance.store import (
    file_sha256,
    load_json_artifact,
    persist_immutable_artifact,
)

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
    "file_sha256",
    "load_json_artifact",
    "load_technical_evidence_set",
    "persist_ai_audit",
    "persist_automated_eligibility",
    "persist_automated_freeze",
    "persist_data_technical_policy",
    "persist_equivalence_audit",
    "persist_immutable_artifact",
]
