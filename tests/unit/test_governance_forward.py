from __future__ import annotations

import json
from pathlib import Path

import pytest

from etf_strategy_admission.artifacts import write_json
from etf_strategy_admission.governance import (
    build_data_governance_policy,
    build_equivalence_approval,
    build_forward_eligibility,
    build_strategy_freeze,
    persist_data_governance_policy,
    persist_equivalence_approval,
    persist_forward_eligibility,
    persist_strategy_freeze,
)


def _artifacts(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    candidate = tmp_path / "candidate.json"
    write_json(
        candidate,
        {
            "status": "PASS",
            "strategy_id": "etf_momentum_return",
            "strategy_version": "v2",
            "source_evidence_id": "source-1",
            "expected_sha256": "expected",
            "actual_sha256": "actual",
        },
    )
    approval = build_equivalence_approval(
        candidate,
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        source_evidence_id="source-1",
        timing_checked=True,
        source_independence_checked=True,
        universe_checked=True,
        ranking_checked=True,
        weighting_checked=True,
        decision="verified",
        reviewer="reviewer",
        reviewed_at="2026-08-01T00:00:00+00:00",
        notes="manual review",
    )
    approval_path = persist_equivalence_approval(approval, tmp_path)
    policy = build_data_governance_policy(
        provider="Tencent",
        source_version="2026-07",
        exporter_release="exporter-1",
        exporter_sha256="exporter-hash",
        dataset_schemas={"etf_market_daily": "1.0"},
        timezone="Asia/Shanghai",
        adjustment_policy="unadjusted_close_and_qfq_reference",
        known_at_policy="bundle_manifest_known_at",
        pit_policy="no_future_rows",
        purpose="official ETF forward paper",
        authorization_reference="AUTH-1",
        data_approver="data-owner",
        quality_approver="quality-owner",
        effective_from="2026-01-01T00:00:00+00:00",
        expires_at="2027-01-01T00:00:00+00:00",
    )
    policy_path = persist_data_governance_policy(policy, tmp_path)
    trial_path = tmp_path / "trial_census.json"
    write_json(trial_path, {"trial_census_status": "complete", "trial_census_id": "trial-1"})
    baseline_path = tmp_path / "baseline.json"
    write_json(
        baseline_path,
        {
            "status": "PASS",
            "decision": "PASS",
            "strategy_id": "etf_momentum_return",
            "strategy_version": "v2",
            "hard_blocks": [],
        },
    )
    return candidate, approval_path, policy_path, trial_path, baseline_path


def test_governance_artifacts_are_hash_bound_and_idempotent(tmp_path: Path) -> None:
    _, approval_path, policy_path, trial_path, baseline_path = _artifacts(tmp_path)
    freeze = build_strategy_freeze(
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        card_sha256="card",
        profile_sha256="profile",
        data_requirements_sha256="requirements",
        strategy_artifact_sha256="strategy",
        analysis_v2_artifact_sha256="analysis-v2",
        equivalence_approval=approval_path,
        trial_census=trial_path,
        data_policy=policy_path,
        baseline_run=baseline_path,
        observed_through="2026-07-31",
        forward_start_after="2026-07-31",
        execution_policy_id="etf_execution_policy",
        execution_policy_version="2.0",
        approver="approver",
        reason="freeze official golden strategy",
    )
    freeze_path = persist_strategy_freeze(freeze, tmp_path)
    assert persist_strategy_freeze(freeze, tmp_path) == freeze_path
    eligibility = build_forward_eligibility(
        freeze=freeze_path,
        data_policy=policy_path,
        equivalence_approval=approval_path,
        trial_census=trial_path,
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        lifecycle_status="paper",
        valid_from="2026-08-01",
        valid_until="2027-01-01",
    )
    eligibility_path = persist_forward_eligibility(eligibility, tmp_path)
    assert eligibility.allowed
    raw = json.loads(eligibility_path.read_text(encoding="utf-8"))
    assert raw["evidence_class"] == "official"


def test_equivalence_and_trial_gates_fail_closed(tmp_path: Path) -> None:
    candidate, _, policy_path, trial_path, baseline_path = _artifacts(tmp_path)
    with pytest.raises(ValueError, match="all equivalence"):
        build_equivalence_approval(
            candidate,
            strategy_id="etf_momentum_return",
            strategy_version="v2",
            source_evidence_id="source-1",
            timing_checked=True,
            source_independence_checked=False,
            universe_checked=True,
            ranking_checked=True,
            weighting_checked=True,
            decision="verified",
            reviewer="reviewer",
            reviewed_at="2026-08-01T00:00:00+00:00",
            notes="incomplete",
        )
    incomplete_trial = tmp_path / "incomplete.json"
    write_json(incomplete_trial, {"trial_census_status": "missing"})
    approval = build_equivalence_approval(
        candidate,
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        source_evidence_id="source-1",
        timing_checked=True,
        source_independence_checked=True,
        universe_checked=True,
        ranking_checked=True,
        weighting_checked=True,
        decision="verified",
        reviewer="reviewer",
        reviewed_at="2026-08-01T00:00:00+00:00",
        notes="ok",
    )
    approval_path = persist_equivalence_approval(approval, tmp_path / "other")
    with pytest.raises(ValueError, match="complete trial census"):
        build_strategy_freeze(
            strategy_id="etf_momentum_return",
            strategy_version="v2",
            card_sha256="c",
            profile_sha256="p",
            data_requirements_sha256="d",
            strategy_artifact_sha256="s",
            analysis_v2_artifact_sha256="a",
            equivalence_approval=approval_path,
            trial_census=incomplete_trial,
            data_policy=policy_path,
            baseline_run=baseline_path,
            observed_through="2026-07-31",
            forward_start_after="2026-07-31",
            execution_policy_id="e",
            execution_policy_version="2",
            approver="a",
            reason="r",
        )
