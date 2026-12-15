from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.automated_governance import (
    build_ai_audit,
    build_data_technical_policy,
    build_equivalence_audit,
    build_technical_evidence_set,
    load_technical_evidence_set,
    persist_ai_audit,
    persist_equivalence_audit,
)
from etf_strategy_admission.data.bundle import write_bundle_manifest


def _candidate() -> dict[str, object]:
    return {
        "status": "PASS",
        "precision": 1.0,
        "recall": 1.0,
        "jaccard": 1.0,
        "weight_status": "PASS",
        "weight_mae": 0.0,
        "thresholds": {"min_precision": 0.99, "min_recall": 0.99},
        "source_evidence_id": "source_exact_v1",
    }


def _write_minimal_bundle(bundle: Path) -> Path:
    bundle.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "listing_date": ["2015-01-01"],
            "delisting_date": [None],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["CSI300"],
            "clone_group_id": ["510300.SH"],
        }
    ).to_parquet(bundle / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-07-31")],
            "security_code": ["510300.SH"],
            "open": [4.1],
            "close": [4.2],
            "amount": [1_000_000.0],
            "known_at": [pd.Timestamp("2026-07-31 20:30", tz="Asia/Shanghai")],
        }
    ).to_parquet(bundle / "etf_market_daily.parquet", index=False)
    write_bundle_manifest(
        bundle,
        source_provider="tencent_fqkline+eastmoney_nav",
        source_version="2026-07-31/qfq-day",
        bundle_id="fixture_tencent_20260731",
        exporter_release="test@1",
        exporter_sha256="a" * 64,
        adjustment_policy="qfq",
        known_at_policy="operational_capture/v1",
        pit_policy="no_future_rows",
    )
    return bundle


def test_data_policy_binds_source_configuration(tmp_path: Path) -> None:
    root = Path(__file__).parents[2]
    bundle = _write_minimal_bundle(tmp_path / "bundle")
    policy = build_data_technical_policy(
        bundle,
        source_config=root / "config/data_sources.yaml",
    )
    assert policy["technical_status"] == "PASS"
    assert policy["source_config_sha256"]
    assert set(policy["configured_source_ids"]) == {
        "tencent_fqkline",
        "eastmoney_kline",
        "eastmoney_nav",
        "eastmoney_corporate_actions",
        "purchased_export",
    }


def test_data_policy_blocks_source_configuration_drift(tmp_path: Path) -> None:
    root = Path(__file__).parents[2]
    bundle = _write_minimal_bundle(tmp_path / "bundle")
    source_config = tmp_path / "sources.yaml"
    source_config.write_text(
        (root / "config/data_sources.yaml")
        .read_text(encoding="utf-8")
        .replace("source_id: tencent_fqkline", "source_id: drifted_source")
        .replace("adapter: tencent_fqkline", "adapter: drifted_adapter")
        .replace("provider: Tencent", "provider: DriftedProvider"),
        encoding="utf-8",
    )
    policy = build_data_technical_policy(bundle, source_config=source_config)
    assert policy["technical_status"] == "BLOCK"
    assert "source_config_provider_mismatch" in policy["hard_blocks"]


def test_automated_audit_and_equivalence_have_no_human_gate(tmp_path: Path) -> None:
    candidate = _candidate()
    policy = {"technical_status": "PASS", "policy_id": "policy"}
    trial = {"trial_census_status": "populated", "source_evidence_id": "trials"}
    release = {"release_sha256": "release"}
    audit = build_ai_audit(
        candidate_report=candidate,
        data_policy=policy,
        trial_census=trial,
        release_manifest=release,
    )
    assert audit["audit_status"] == "PASS"
    assert audit["auditor_type"] == "automated_ai_judge"
    audit_path = persist_ai_audit(audit, tmp_path / "audit")
    equivalence = build_equivalence_audit(
        candidate,
        json.loads(audit_path.read_text(encoding="utf-8")),
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        source_evidence_id="source_exact_v1",
    )
    assert equivalence["decision"] == "verified"
    assert equivalence["human_review_required"] is False
    persist_equivalence_audit(equivalence, tmp_path / "equivalence")


def test_technical_evidence_set_binds_absolute_paths_and_hashes(tmp_path: Path) -> None:
    files: dict[str, Path] = {}
    for name in (
        "candidate_report",
        "data_policy",
        "equivalence_audit",
        "ai_audit",
        "trial_census",
        "freeze",
        "eligibility",
        "release_manifest",
    ):
        path = tmp_path / f"{name}.json"
        payload = {"name": name, "allowed": name == "eligibility"}
        path.write_text(json.dumps(payload), encoding="utf-8")
        files[name] = path
    output = build_technical_evidence_set(root=tmp_path / "evidence", **files)
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["status"] == "PASS"
    assert all(Path(item["path"]).is_absolute() for item in payload["artifacts"].values())


def test_ai_audit_never_overrides_hard_block() -> None:
    audit = build_ai_audit(
        candidate_report={**_candidate(), "status": "BLOCK"},
        data_policy={"technical_status": "PASS"},
        trial_census={"trial_census_status": "populated"},
        release_manifest={"release_sha256": "release"},
    )
    assert audit["audit_status"] == "BLOCK"
    assert "candidate_status" in audit["hard_blocks"]


def test_trial_matrix_is_required_when_loading_personal_evidence(tmp_path: Path) -> None:
    files: dict[str, Path] = {}
    for name in (
        "candidate_report",
        "data_policy",
        "equivalence_audit",
        "ai_audit",
        "trial_census",
        "freeze",
        "eligibility",
        "release_manifest",
    ):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({"name": name, "allowed": True}), encoding="utf-8")
        files[name] = path
    output = build_technical_evidence_set(root=tmp_path / "evidence", **files)
    with pytest.raises(ValueError, match="trial_matrix"):
        load_technical_evidence_set(output)
