"""Unit tests for C7 governance dual-track, lockbox, lifecycle, and supply-chain security fixes."""

from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import yaml

from etf_strategy_admission.ai_judge import run_structured_judge
from etf_strategy_admission.artifacts import artifact_hashes, write_json
from etf_strategy_admission.automated_governance import (
    build_ai_audit,
    build_automated_eligibility,
    build_automated_freeze,
    build_equivalence_audit,
    build_technical_evidence_set,
    load_technical_evidence_set,
    persist_ai_audit,
    persist_automated_eligibility,
    persist_automated_freeze,
    persist_equivalence_audit,
)
from etf_strategy_admission.dependency.equivalence import (
    verify_equivalence_claim,
    write_equivalence_report,
)
from etf_strategy_admission.dependency.lock import write_wheel_lock as write_dep_wheel_lock
from etf_strategy_admission.dependency.registry_lock import write_registry_lock
from etf_strategy_admission.dependency.wheel_lock import (
    _wheel_metadata,
    verify_wheel_lock,
    write_wheel_lock,
)
from etf_strategy_admission.governance import (
    build_data_governance_policy,
    build_equivalence_approval,
    build_forward_eligibility,
    build_strategy_freeze,
    load_json_artifact,
    persist_data_governance_policy,
    persist_equivalence_approval,
    persist_strategy_freeze,
)
from etf_strategy_admission.lifecycle import (
    build_activation_plan,
    create_approval,
    persist_activation_plan,
    persist_approval,
)
from etf_strategy_admission.lockbox import (
    build_lockbox_from_run,
    persist_lockbox,
    verify_lockbox,
)
from etf_strategy_admission.registry import discover_strategy_registry

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_governance_fixtures(
    tmp_path: Path, *, strategy_id: str = "strat_a", strategy_version: str = "v1"
) -> dict[str, Path]:
    candidate = tmp_path / f"{strategy_id}_candidate.json"
    write_json(
        candidate,
        {
            "status": "PASS",
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
            "source_evidence_id": "src-1",
            "expected_sha256": "exp",
            "actual_sha256": "act",
        },
    )
    approval = build_equivalence_approval(
        candidate,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        source_evidence_id="src-1",
        timing_checked=True,
        source_independence_checked=True,
        universe_checked=True,
        ranking_checked=True,
        weighting_checked=True,
        decision="verified",
        reviewer="rev",
        reviewed_at="2026-08-01T00:00:00+00:00",
        notes="ok",
    )
    approval_path = persist_equivalence_approval(approval, tmp_path / "approvals")
    policy = build_data_governance_policy(
        provider="Tencent",
        source_version="2026-07",
        exporter_release="exp-1",
        exporter_sha256="h" * 64,
        dataset_schemas={"etf_market_daily": "1.0"},
        timezone="Asia/Shanghai",
        adjustment_policy="qfq",
        known_at_policy="bundle_manifest_known_at",
        pit_policy="no_future_rows",
        purpose="paper",
        authorization_reference="AUTH-1",
        data_approver="owner",
        quality_approver="qa",
        effective_from="2026-01-01T00:00:00+00:00",
        expires_at="2027-01-01T00:00:00+00:00",
    )
    policy_path = persist_data_governance_policy(policy, tmp_path / "policies")
    trial_path = tmp_path / f"{strategy_id}_trial.json"
    write_json(
        trial_path,
        {
            "trial_census_status": "complete",
            "trial_census_id": f"trial-{strategy_id}",
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
        },
    )
    baseline_path = tmp_path / f"{strategy_id}_baseline.json"
    write_json(
        baseline_path,
        {
            "status": "PASS",
            "hard_blocks": [],
            "decision": "PASS",
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
        },
    )
    return {
        "candidate": candidate,
        "approval": approval_path,
        "policy": policy_path,
        "trial": trial_path,
        "baseline": baseline_path,
    }


def _build_complete_run(
    tmp_path: Path,
    *,
    run_id: str = "run_20260801",
    strategy_id: str = "strat_a",
    strategy_version: str = "v1",
    run_status: str = "COMPLETE",
) -> Path:
    run_root = tmp_path / run_id
    strat_dir = run_root / "strategies" / strategy_id
    strat_dir.mkdir(parents=True)
    write_json(run_root / "config_snapshot.json", {"end": "2026-07-31"})
    write_json(run_root / "data_snapshot.json", {"bundle_id": "b1"})
    write_json(strat_dir / "runtime_spec.json", {"strategy_id": strategy_id})
    write_json(strat_dir / "profile_snapshot.json", {"profile_id": "default"})
    pd.DataFrame({"trade_date": ["2026-07-31"], "net_return": [0.01]}).to_parquet(
        strat_dir / "daily_portfolio_pnl.parquet", index=False
    )
    pd.DataFrame(
        [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "admission_decision": "Promote",
                "equivalence_status": "verified",
                "hard_block_codes": "",
            }
        ]
    ).to_csv(run_root / "decision_table.csv", index=False)
    write_json(
        run_root / "run_status.json",
        {"run_id": run_id, "status": run_status, "errors": []},
    )
    manifest = {
        "schema_version": "etf_admission_manifest/1.0",
        "run_id": run_id,
        "run_status": run_status,
        "artifacts": artifact_hashes(run_root),
    }
    write_json(run_root / "manifest.json", manifest)
    return run_root


def _make_wheel(
    wheel_path: Path,
    *,
    dist_name: str = "etf_demo",
    version: str = "1.2.3",
    strategy_id: str = "etf_demo",
    readme_body: str = "Simple demo wheel.",
) -> Path:
    metadata = f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n\n{readme_body}\n"
    dist_info = f"{dist_name.replace('-', '_')}-{version}.dist-info"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{dist_info}/METADATA", metadata)
        zf.writestr(f"{dist_name}/strategy.yaml", f"strategy_id: {strategy_id}\n")
    return wheel_path


def _load_release_integrity_module():
    source = Path(__file__).resolve().parents[2] / "tools" / "release_integrity.py"
    spec = importlib.util.spec_from_file_location("release_integrity_c7", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. governance.py: cross-strategy binding & strict JSON
# ---------------------------------------------------------------------------


def test_governance_freeze_blocks_cross_strategy_grafting(tmp_path: Path) -> None:
    fx_a = _build_governance_fixtures(tmp_path / "a", strategy_id="strat_a", strategy_version="v1")
    fx_b = _build_governance_fixtures(tmp_path / "b", strategy_id="strat_b", strategy_version="v1")

    # Graft strat_a's equivalence_approval onto strat_b's freeze
    with pytest.raises(ValueError, match="equivalence approval identity mismatch"):
        build_strategy_freeze(
            strategy_id="strat_b",
            strategy_version="v1",
            card_sha256="c",
            profile_sha256="p",
            data_requirements_sha256="d",
            strategy_artifact_sha256="s",
            analysis_v2_artifact_sha256="a",
            equivalence_approval=fx_a["approval"],
            trial_census=fx_b["trial"],
            data_policy=fx_b["policy"],
            baseline_run=fx_b["baseline"],
            observed_through="2026-07-31",
            forward_start_after="2026-07-31",
            execution_policy_id="ep",
            execution_policy_version="1.0",
            approver="app",
            reason="freeze",
        )

    # Graft strat_a's trial_census onto strat_b's freeze
    with pytest.raises(ValueError, match="trial census identity mismatch"):
        build_strategy_freeze(
            strategy_id="strat_b",
            strategy_version="v1",
            card_sha256="c",
            profile_sha256="p",
            data_requirements_sha256="d",
            strategy_artifact_sha256="s",
            analysis_v2_artifact_sha256="a",
            equivalence_approval=fx_b["approval"],
            trial_census=fx_a["trial"],
            data_policy=fx_b["policy"],
            baseline_run=fx_b["baseline"],
            observed_through="2026-07-31",
            forward_start_after="2026-07-31",
            execution_policy_id="ep",
            execution_policy_version="1.0",
            approver="app",
            reason="freeze",
        )

    # Graft strat_a's baseline_run onto strat_b's freeze
    with pytest.raises(ValueError, match="baseline run identity mismatch"):
        build_strategy_freeze(
            strategy_id="strat_b",
            strategy_version="v1",
            card_sha256="c",
            profile_sha256="p",
            data_requirements_sha256="d",
            strategy_artifact_sha256="s",
            analysis_v2_artifact_sha256="a",
            equivalence_approval=fx_b["approval"],
            trial_census=fx_b["trial"],
            data_policy=fx_b["policy"],
            baseline_run=fx_a["baseline"],
            observed_through="2026-07-31",
            forward_start_after="2026-07-31",
            execution_policy_id="ep",
            execution_policy_version="1.0",
            approver="app",
            reason="freeze",
        )


def test_governance_eligibility_blocks_cross_strategy_approval_and_strict_json(
    tmp_path: Path,
) -> None:
    fx_a = _build_governance_fixtures(tmp_path / "a", strategy_id="strat_a", strategy_version="v1")
    fx_b = _build_governance_fixtures(tmp_path / "b", strategy_id="strat_b", strategy_version="v1")
    freeze_a = build_strategy_freeze(
        strategy_id="strat_a",
        strategy_version="v1",
        card_sha256="c",
        profile_sha256="p",
        data_requirements_sha256="d",
        strategy_artifact_sha256="s",
        analysis_v2_artifact_sha256="a",
        equivalence_approval=fx_a["approval"],
        trial_census=fx_a["trial"],
        data_policy=fx_a["policy"],
        baseline_run=fx_a["baseline"],
        observed_through="2026-07-31",
        forward_start_after="2026-07-31",
        execution_policy_id="ep",
        execution_policy_version="1.0",
        approver="app",
        reason="freeze",
    )
    freeze_path = persist_strategy_freeze(freeze_a, tmp_path / "freezes")
    elig = build_forward_eligibility(
        freeze=freeze_path,
        data_policy=fx_a["policy"],
        equivalence_approval=fx_b["approval"],
        trial_census=fx_b["trial"],
        strategy_id="strat_a",
        strategy_version="v1",
        lifecycle_status="paper",
        valid_from="2026-08-01",
        valid_until="2027-01-01",
    )
    assert not elig.allowed
    assert "equivalence_identity_mismatch" in elig.hard_blocks
    assert "trial_census_identity_mismatch" in elig.hard_blocks

    nan_file = tmp_path / "nan.json"
    nan_file.write_text('{"score": NaN}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        load_json_artifact(nan_file)


# ---------------------------------------------------------------------------
# 2. automated_governance.py: input_hashes & cross-strategy grafting
# ---------------------------------------------------------------------------


def _build_automated_chain(
    tmp_path: Path,
    *,
    strategy_id: str = "strat_a",
    strategy_version: str = "v1",
) -> dict[str, Any]:
    root = tmp_path / strategy_id
    root.mkdir(parents=True, exist_ok=True)
    candidate = {
        "status": "PASS",
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "precision": 1.0,
        "recall": 1.0,
        "jaccard": 1.0,
        "weight_status": "PASS",
        "weight_mae": 0.0,
        "thresholds": {"min_precision": 0.99, "min_recall": 0.99},
        "source_evidence_id": f"src_{strategy_id}",
    }
    candidate_path = root / "candidate.json"
    write_json(candidate_path, candidate)
    policy = {"technical_status": "PASS", "policy_id": "pol-1"}
    policy_path = root / "policy.json"
    write_json(policy_path, policy)
    trial = {
        "trial_census_status": "populated",
        "source_evidence_id": f"src_{strategy_id}",
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "trial_count_total": 1,
    }
    trial_path = root / "trial.json"
    write_json(trial_path, trial)
    matrix_path = root / "trial_matrix.csv"
    matrix_path.write_text(
        "trial_id,run_id,profile_id,config_sha256,run_manifest_sha256,"
        "source_evidence_id,run_status,start,end\n"
        f"t1,r1,p1,c1,m1,src_{strategy_id},COMPLETE,2024-01-01,2026-07-31\n",
        encoding="utf-8",
    )
    release = {"release_sha256": "rel-hash-1"}
    release_path = root / "release.json"
    write_json(release_path, release)
    from etf_strategy_admission.artifacts import sha256_file

    trial["profile_id"] = "p1"
    write_json(trial_path, trial)
    baseline = dict(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        status="COMPLETE",
        decision="PASS",
        run_id="r1",
        profile_id="p1",
        profile_sha256="c1",
        rule_sha256="rules",
        execution="paper_next_open_v2",
    )
    for key in ("snapshot_manifest", "run_manifest", "decision_file"):
        file = root / (key + ".json")
        write_json(file, baseline)
        baseline[key] = file.name
        baseline[key + "_sha256"] = sha256_file(file)
    matrix_path.write_text(
        matrix_path.read_text().replace(",m1,", "," + baseline["run_manifest_sha256"] + ",")
    )
    baseline_path = root / "baseline.json"
    write_json(baseline_path, baseline)

    ai_audit = build_ai_audit(
        candidate_report=candidate,
        data_policy=policy,
        trial_census=trial,
        release_manifest=release,
        trial_matrix=matrix_path,
    )
    ai_path = persist_ai_audit(ai_audit, root / "ai")
    ai_loaded = json.loads(ai_path.read_text(encoding="utf-8"))

    equiv = build_equivalence_audit(
        candidate,
        ai_loaded,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        source_evidence_id=f"src_{strategy_id}",
    )
    equiv_path = persist_equivalence_audit(equiv, root / "equiv")

    freeze = build_automated_freeze(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        dependency_hashes={"dep": "h1", "profile_sha256": "c1"},
        data_policy=policy_path,
        equivalence_audit=equiv_path,
        trial_census=trial_path,
        trial_matrix=matrix_path,
        baseline_run=baseline_path,
        release_manifest=release_path,
        observed_through="2026-07-31",
        forward_start_after="2026-07-31",
    )
    freeze_path = persist_automated_freeze(freeze, root / "freeze")

    elig = build_automated_eligibility(
        freeze=freeze_path,
        data_policy=policy_path,
        equivalence_audit=equiv_path,
        ai_audit=ai_path,
        trial_census=trial_path,
        trial_matrix=matrix_path,
        release_manifest=release_path,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        valid_from="2026-08-01",
        valid_until="2027-01-01",
    )
    elig_path = persist_automated_eligibility(elig, root / "elig")

    ev_path = build_technical_evidence_set(
        root=root / "evidence",
        data_policy=policy_path,
        equivalence_audit=equiv_path,
        ai_audit=ai_path,
        trial_census=trial_path,
        trial_matrix=matrix_path,
        freeze=freeze_path,
        eligibility=elig_path,
        release_manifest=release_path,
        candidate_report=candidate_path,
    )
    return {
        "candidate": candidate,
        "candidate_path": candidate_path,
        "policy_path": policy_path,
        "trial_path": trial_path,
        "matrix_path": matrix_path,
        "release_path": release_path,
        "baseline_path": baseline_path,
        "ai_loaded": ai_loaded,
        "ai_path": ai_path,
        "equiv_path": equiv_path,
        "freeze_path": freeze_path,
        "elig": elig,
        "elig_path": elig_path,
        "ev_path": ev_path,
    }


def test_automated_governance_happy_path_and_grafting_blocked(tmp_path: Path) -> None:
    chain_a = _build_automated_chain(tmp_path, strategy_id="strat_a", strategy_version="v1")
    chain_b = _build_automated_chain(tmp_path, strategy_id="strat_b", strategy_version="v1")

    assert chain_a["elig"]["allowed"] is True
    ev, resolved = load_technical_evidence_set(chain_a["ev_path"])
    assert ev["status"] == "PASS"
    assert "ai_audit" in resolved

    # Graft strat_a's ai_audit onto strat_b's candidate_report
    grafted_equiv = build_equivalence_audit(
        chain_b["candidate"],
        chain_a["ai_loaded"],
        strategy_id="strat_b",
        strategy_version="v1",
        source_evidence_id="src_strat_b",
    )
    assert grafted_equiv["decision"] == "rejected"
    assert "ai_audit_candidate_report_hash_mismatch" in grafted_equiv["hard_blocks"]

    # Graft strat_a's ai_audit into strat_b's eligibility
    grafted_elig = build_automated_eligibility(
        freeze=chain_b["freeze_path"],
        data_policy=chain_b["policy_path"],
        equivalence_audit=chain_b["equiv_path"],
        ai_audit=chain_a["ai_path"],
        trial_census=chain_b["trial_path"],
        trial_matrix=chain_b["matrix_path"],
        release_manifest=chain_b["release_path"],
        strategy_id="strat_b",
        strategy_version="v1",
        valid_from="2026-08-01",
        valid_until="2027-01-01",
    )
    assert grafted_elig["allowed"] is False
    assert "equivalence_ai_audit_id_mismatch" in grafted_elig["hard_blocks"]
    assert "ai_audit_candidate_report_hash_mismatch" in grafted_elig["hard_blocks"]

    # Graft strat_a's ai_audit into strat_b's technical_evidence_set
    grafted_ev = build_technical_evidence_set(
        root=tmp_path / "grafted_ev",
        data_policy=chain_b["policy_path"],
        equivalence_audit=chain_b["equiv_path"],
        ai_audit=chain_a["ai_path"],
        trial_census=chain_b["trial_path"],
        trial_matrix=chain_b["matrix_path"],
        freeze=chain_b["freeze_path"],
        eligibility=chain_b["elig_path"],
        release_manifest=chain_b["release_path"],
        candidate_report=chain_b["candidate_path"],
    )
    with pytest.raises(ValueError, match="input_hashes mismatch"):
        load_technical_evidence_set(grafted_ev)

    # Strict JSON rejects NaN in automated governance inputs
    nan_policy = tmp_path / "nan_policy.json"
    nan_policy.write_text('{"technical_status": "PASS", "x": Infinity}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        build_automated_freeze(
            strategy_id="strat_a",
            strategy_version="v1",
            dependency_hashes={},
            data_policy=nan_policy,
            equivalence_audit=chain_a["equiv_path"],
            trial_census=chain_a["trial_path"],
            baseline_run=chain_a["baseline_path"],
            release_manifest=chain_a["release_path"],
            observed_through="2026-07-31",
            forward_start_after="2026-07-31",
        )


# ---------------------------------------------------------------------------
# 3. lifecycle.py: unconditional effective_from & allocation NaN/bounds
# ---------------------------------------------------------------------------


def test_lifecycle_activation_plan_unconditional_effective_from_and_nan_rejection(
    tmp_path: Path,
) -> None:
    future_time = datetime.now(timezone.utc) + timedelta(days=10)
    future_approval = create_approval(
        strategy_id="s1",
        strategy_version="v1",
        from_status="admission_validated",
        to_status="paper",
        decision_run_id="r1",
        decision_sha256="sha1",
        approver="owner",
        reason="scheduled activation",
        effective_from=future_time,
    )
    # Even when as_of is None, effective_from MUST be checked against current UTC time
    plan_future = build_activation_plan(
        strategy_id="s1",
        strategy_version="v1",
        lifecycle_status="paper",
        desired_allocation=0.2,
        decision="Promote",
        approval=future_approval,
        as_of=None,
    )
    assert plan_future.allowed is False
    assert "APPROVAL_NOT_YET_EFFECTIVE" in plan_future.hard_blocks

    past_approval = create_approval(
        strategy_id="s1",
        strategy_version="v1",
        from_status="admission_validated",
        to_status="paper",
        decision_run_id="r1",
        decision_sha256="sha1",
        approver="owner",
        reason="active",
        effective_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    for bad_rec in (float("nan"), float("inf"), float("-inf"), -0.1, 1.5, True):
        plan_bad_rec = build_activation_plan(
            strategy_id="s1",
            strategy_version="v1",
            lifecycle_status="paper",
            desired_allocation=0.2,
            recommended_max_allocation=bad_rec,  # type: ignore[arg-type]
            decision="Promote",
            approval=past_approval,
            as_of=datetime(2026, 8, 1, tzinfo=timezone.utc),
        )
        assert plan_bad_rec.allowed is False
        assert "recommended_max_allocation_invalid" in plan_bad_rec.hard_blocks
        assert plan_bad_rec.desired_allocation == 0.0
        assert plan_bad_rec.recommended_max_allocation is None

    for bad_desired in (float("nan"), float("inf"), -0.01, 1.01):
        plan_bad_des = build_activation_plan(
            strategy_id="s1",
            strategy_version="v1",
            lifecycle_status="paper",
            desired_allocation=bad_desired,
            recommended_max_allocation=0.5,
            decision="Promote",
            approval=past_approval,
            as_of=datetime(2026, 8, 1, tzinfo=timezone.utc),
        )
        assert plan_bad_des.allowed is False
        assert "allocation_out_of_range" in plan_bad_des.hard_blocks
        assert plan_bad_des.desired_allocation == 0.0

    # Strict JSON on persist_approval / persist_activation_plan conflict check
    approval_path = persist_approval(past_approval, tmp_path)
    approval_path.write_text('{"bad": NaN}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        persist_approval(past_approval, tmp_path)

    valid_plan = build_activation_plan(
        strategy_id="s1",
        strategy_version="v1",
        lifecycle_status="paper",
        desired_allocation=0.2,
        recommended_max_allocation=0.5,
        decision="Promote",
        approval=past_approval,
        as_of=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    assert valid_plan.allowed is True
    plan_path = persist_activation_plan(valid_plan, tmp_path)
    plan_path.write_text('{"desired_allocation": NaN}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        persist_activation_plan(valid_plan, tmp_path)


# ---------------------------------------------------------------------------
# 4. ai_judge.py: reject NaN/Inf confidence & hash full payload
# ---------------------------------------------------------------------------


def test_ai_judge_hashes_full_payload_and_rejects_non_finite_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ETF_AI_JUDGE_COMMAND", raising=False)
    monkeypatch.setenv("ETF_AI_MIN_CONFIDENCE", "0.90")

    res_a = run_structured_judge({"score": 1.0}, technical_status="PASS", technical_blocks=[])
    res_b = run_structured_judge({"score": 2.0}, technical_status="PASS", technical_blocks=[])
    assert res_a["prompt_sha256"] != res_b["prompt_sha256"]

    # NaN in ETF_AI_MIN_CONFIDENCE must fail closed
    monkeypatch.setenv("ETF_AI_MIN_CONFIDENCE", "nan")
    res_nan_cfg = run_structured_judge({"score": 1.0}, technical_status="PASS", technical_blocks=[])
    assert res_nan_cfg["decision"] == "BLOCK"
    assert "ai_judge_min_confidence_invalid" in res_nan_cfg["findings"]

    # External judge returning NaN / Infinity / out-of-range confidence must fail closed
    monkeypatch.setenv("ETF_AI_MIN_CONFIDENCE", "0.90")
    for raw_stdout in (
        '{"decision": "PASS", "confidence": NaN}',
        '{"decision": "PASS", "confidence": Infinity}',
        '{"decision": "PASS", "confidence": "nan"}',
        '{"decision": "PASS", "confidence": "inf"}',
        '{"decision": "PASS", "confidence": 1.5}',
        '{"decision": "PASS", "confidence": true}',
    ):
        monkeypatch.setenv(
            "ETF_AI_JUDGE_COMMAND",
            f"{sys.executable} -c 'import sys; print({raw_stdout!r})'",
        )
        out = run_structured_judge({"score": 1.0}, technical_status="PASS", technical_blocks=[])
        assert out["decision"] == "BLOCK", f"expected BLOCK for {raw_stdout}"
        assert out["confidence"] == 0.0

    # Non-finite payload must fail closed rather than emit non-standard JSON
    with pytest.raises(ValueError):
        run_structured_judge({"score": float("nan")}, technical_status="PASS", technical_blocks=[])


# ---------------------------------------------------------------------------
# 5. lockbox.py: run_status == COMPLETE, manifest hashes, verify_lockbox
# ---------------------------------------------------------------------------


def test_lockbox_enforces_complete_status_manifest_hashes_and_verify(tmp_path: Path) -> None:
    run_root = _build_complete_run(tmp_path)
    record = build_lockbox_from_run(
        run_root,
        strategy_id="strat_a",
        strategy_version="v1",
        approver="lead",
        reason="verified promotion",
    )
    lockbox_path = persist_lockbox(record, tmp_path / "lockboxes")

    receipt = verify_lockbox(lockbox_path, run_root)
    assert receipt["status"] == "PASS"
    assert receipt["issues"] == []

    # Incomplete run_status is refused
    incomplete_run = _build_complete_run(tmp_path, run_id="run_incomplete", run_status="FAILED")
    with pytest.raises(ValueError, match="run_status_not_complete"):
        build_lockbox_from_run(
            incomplete_run,
            strategy_id="strat_a",
            strategy_version="v1",
            approver="lead",
            reason="should fail",
        )

    # Tampered run artifact is caught by both build_lockbox_from_run and verify_lockbox
    (run_root / "strategies" / "strat_a" / "runtime_spec.json").write_text(
        '{"strategy_id": "tampered"}', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="manifest_artifact_hash_mismatch"):
        build_lockbox_from_run(
            run_root,
            strategy_id="strat_a",
            strategy_version="v1",
            approver="lead",
            reason="tampered",
        )
    bad_receipt = verify_lockbox(lockbox_path, run_root)
    assert bad_receipt["status"] == "BLOCK"
    assert any("hash_mismatch" in item for item in bad_receipt["issues"])

    # Tampered lockbox.json field triggers lockbox_id_mismatch
    tampered_lockbox = tmp_path / "tampered_lockbox.json"
    raw = json.loads(lockbox_path.read_text(encoding="utf-8"))
    raw["approver"] = "attacker"
    tampered_lockbox.write_text(json.dumps(raw), encoding="utf-8")
    tampered_receipt = verify_lockbox(tampered_lockbox, run_root)
    assert tampered_receipt["status"] == "BLOCK"
    assert "lockbox_id_mismatch" in tampered_receipt["issues"]


# ---------------------------------------------------------------------------
# 6. dependency/*: atomic writes, wheel_lock path traversal & METADATA parser, allow_nan
# ---------------------------------------------------------------------------


def test_wheel_lock_blocks_path_traversal_missing_filename_and_readme_spoofing(
    tmp_path: Path,
) -> None:
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    # README contains spoofed Version: and Name: lines after the blank line
    spoofed_readme = "Usage instructions:\nName: evil_spoof\nVersion: 9.9.9\n"
    whl = _make_wheel(
        wheel_dir / "etf_demo-1.2.3-py3-none-any.whl",
        dist_name="etf_demo",
        version="1.2.3",
        strategy_id="etf_demo",
        readme_body=spoofed_readme,
    )
    # [F1-9] email.parser must read headers only, ignoring README body
    name, version, strat_id = _wheel_metadata(whl)
    assert name == "etf_demo"
    assert version == "1.2.3"
    assert strat_id == "etf_demo"

    # [F1-8] Atomic lock writes for wheel_lock and dependency/lock
    lock_out = tmp_path / "strategy_wheels.lock.yaml"
    write_wheel_lock(wheel_dir, lock_out)
    assert verify_wheel_lock(lock_out, wheel_dir)["status"] == "PASS"
    assert not list(tmp_path.glob("*.tmp"))

    dep_lock_out = tmp_path / "dep.lock.yaml"
    write_dep_wheel_lock(whl, dep_lock_out, package="etf_demo", source_commit="abc123")
    dep_raw = yaml.safe_load(dep_lock_out.read_text(encoding="utf-8"))
    assert dep_raw["version"] == "1.2.3"

    # [F1-6] Path traversal and missing filename must be blocked (never collapsed to "None")
    evil_lock = tmp_path / "evil_wheels.lock.yaml"
    evil_lock.write_text(
        yaml.safe_dump(
            {
                "schema_version": "etf_strategy_wheel_lock/1.0",
                "wheels": [
                    {"filename": "../escape.whl", "sha256": "0" * 64},
                    {"sha256": "1" * 64},
                ],
            }
        ),
        encoding="utf-8",
    )
    evil_receipt = verify_wheel_lock(evil_lock, wheel_dir)
    assert evil_receipt["status"] == "BLOCK"
    assert "wheel_filename_invalid:../escape.whl" in evil_receipt["issues"]
    assert "wheel_filename_missing" in evil_receipt["issues"]


def test_equivalence_rejects_nan_on_write_and_read(tmp_path: Path) -> None:
    report_with_nan = {
        "schema_version": "etf_strategy_equivalence/1.0",
        "strategy_id": "s1",
        "strategy_version": "v1",
        "source_evidence_id": "e1",
        "status": "PASS",
        "human_review_required": True,
        "weight_mae": float("nan"),
    }
    with pytest.raises(ValueError):
        write_equivalence_report(report_with_nan, tmp_path / "eq.json")

    nan_on_disk = tmp_path / "eq_nan.json"
    nan_on_disk.write_text(
        '{"schema_version": "etf_strategy_equivalence/1.0", "weight_mae": Infinity}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        verify_equivalence_claim(
            nan_on_disk, strategy_id="s1", strategy_version="v1", source_evidence_id="e1"
        )


# ---------------------------------------------------------------------------
# 7. registry.py: isolated spec_from_file_location loading without sys.path pollution
# ---------------------------------------------------------------------------


def test_registry_isolated_loading_does_not_pollute_sys_path(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[2]
    before_sys_path = list(sys.path)
    meta = pd.DataFrame({"security_code": ["510300.SH"]})
    registry = discover_strategy_registry(
        project_root, meta, strategy_root=project_root / "tests" / "fixtures" / "strategies"
    )
    after_sys_path = list(sys.path)

    assert after_sys_path == before_sys_path
    assert len(registry.list()) >= 2

    # Also test atomic write in write_registry_lock
    lock_file = tmp_path / "registry.lock.yaml"
    write_registry_lock(
        registry, project_root=project_root, output=lock_file, include_fixtures=True
    )
    assert lock_file.is_file()
    assert not list(tmp_path.glob("*.tmp"))


# ---------------------------------------------------------------------------
# 8. tools/release_integrity.py: strict JSON & expanded config coverage
# ---------------------------------------------------------------------------


def test_release_integrity_rejects_nan_json_and_covers_critical_configs(tmp_path: Path) -> None:
    ri = _load_release_integrity_module()
    rel_root = tmp_path / "release"
    cfg_dir = rel_root / "source" / "config"
    cfg_dir.mkdir(parents=True)

    (cfg_dir / "data_sources.yaml").write_text(
        yaml.safe_dump({"schema_version": "etf_data_sources/1.0", "sources": []}),
        encoding="utf-8",
    )
    (cfg_dir / "universe_memberships.yaml").write_text(
        yaml.safe_dump({"schema_version": "universe_registry/1.0", "universes": {}}),
        encoding="utf-8",
    )
    (cfg_dir / "personal_forward.yaml").write_text(
        yaml.safe_dump({"schema_version": "etf_daily_paper/1.0", "mode": "personal_paper"}),
        encoding="utf-8",
    )

    digests = ri.config_digests(rel_root)
    assert "data_sources_sha256" in digests
    assert "universe_memberships_sha256" in digests
    assert "personal_forward_sha256" in digests

    manifest = {
        "release_id": "rel-c7",
        "release_sha256": ri.release_hash(rel_root),
        **digests,
    }
    manifest_path = rel_root / "release_manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert ri.verify(rel_root)["status"] == "PASS"

    # Tamper data_sources.yaml schema -> detected
    (cfg_dir / "data_sources.yaml").write_text("schema_version: bogus/0.1\n", encoding="utf-8")
    tampered = ri.verify(rel_root)
    assert tampered["status"] == "BLOCK"
    assert "data_sources_invalid_schema" in tampered["issues"]
    assert "data_sources_sha256_mismatch" in tampered["issues"]

    # Non-standard JSON constant (NaN) in release_manifest.json -> blocked
    manifest_path.write_text('{"release_sha256": "x", "bad": NaN}', encoding="utf-8")
    nan_receipt = ri.verify(rel_root)
    assert nan_receipt["status"] == "BLOCK"
    assert "release_manifest_invalid_json" in nan_receipt["issues"]


def test_freeze_rejects_unbound_baseline_or_cross_run_trial(tmp_path: Path) -> None:
    from etf_strategy_admission.governance.baseline import check_baseline

    chain = _build_automated_chain(tmp_path, strategy_id="strat_a", strategy_version="v2")
    path = chain["baseline_path"]
    base = json.loads(path.read_text())
    trial = json.loads(chain["trial_path"].read_text())

    def check(doc):
        return check_baseline(path, doc, trial, chain["matrix_path"], "c1", "2026-07-31")

    assert not check(base)
    assert check({"status": "COMPLETE"}) == ["baseline_identity_missing"]
    assert check(dict(base, strategy_version="v1"))
    assert check(dict(base, hard_blocks=["data"]))
    assert check(dict(base, decision="DataBlocked"))
    assert check(dict(base, status="unknown"))
    assert check(dict(base, decision_file_sha256="0" * 64))
    matrix = chain["matrix_path"]
    matrix.write_text(matrix.read_text().replace(",r1,", ",r2,"))
    assert check(base) == ["baseline_trial_mismatch"]
