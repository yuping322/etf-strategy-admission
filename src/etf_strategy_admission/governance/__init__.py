"""Hash-bound governance evidence for official forward paper runs.

The artifacts in this package are deliberately separate from Strategy Cards.
Cards and wheels remain immutable strategy definitions; approvals are appended
as evidence records and selected explicitly by a run configuration.
"""

from __future__ import annotations

from .manual import (
    DataGovernancePolicy,
    EquivalenceApproval,
    ForwardEligibility,
    StrategyFreezeRecord,
    _file_sha256,
    _persist,
    build_data_governance_policy,
    build_equivalence_approval,
    build_forward_eligibility,
    build_strategy_freeze,
    persist_data_governance_policy,
    persist_data_policy_receipt,
    persist_equivalence_approval,
    persist_forward_eligibility,
    persist_strategy_freeze,
    verify_data_policy,
)
from .store import (
    file_sha256,
    load_json_artifact,
    persist_immutable_artifact,
)

__all__ = [
    "DataGovernancePolicy",
    "EquivalenceApproval",
    "ForwardEligibility",
    "StrategyFreezeRecord",
    "_file_sha256",
    "_persist",
    "build_data_governance_policy",
    "build_equivalence_approval",
    "build_forward_eligibility",
    "build_strategy_freeze",
    "file_sha256",
    "load_json_artifact",
    "persist_data_governance_policy",
    "persist_data_policy_receipt",
    "persist_equivalence_approval",
    "persist_forward_eligibility",
    "persist_immutable_artifact",
    "persist_strategy_freeze",
    "verify_data_policy",
]
