from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
import yaml

from etf_strategy_admission.data.bundle import (
    DATASET_READINESS_POLICY,
    verify_bundle_manifest,
    write_bundle_manifest,
)
from etf_strategy_admission.data.governance import (
    build_data_governance_signoff,
    persist_data_governance_signoff,
)
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider


def _write_bundle(root: Path) -> None:
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "listing_date": ["2015-01-01"],
            "delisting_date": [None],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["CSI300"],
            "clone_group_id": ["CSI300"],
        }
    ).to_parquet(root / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-02", periods=3, freq="B"),
            "security_code": ["510300.SH"] * 3,
            "open": [4.0, 4.1, 4.2],
            "close": [4.0, 4.1, 4.2],
            "amount": [1000.0] * 3,
        }
    ).to_parquet(root / "etf_market_daily.parquet", index=False)


def test_bundle_manifest_round_trip_and_provider_snapshot(tmp_path: Path) -> None:
    _write_bundle(tmp_path)
    manifest = write_bundle_manifest(tmp_path, source_provider="test", source_version="1")
    receipt = verify_bundle_manifest(tmp_path, manifest)
    assert receipt["status"] == "PASS"
    assert receipt["source_version"] == "1"
    assert ParquetETFProvider(tmp_path).snapshot()["bundle_manifest"]["status"] == "PASS"
    assert write_bundle_manifest(tmp_path, source_provider="test", source_version="1") == manifest


def test_bundle_manifest_detects_table_drift(tmp_path: Path) -> None:
    _write_bundle(tmp_path)
    manifest = write_bundle_manifest(tmp_path)
    frame = pd.read_parquet(tmp_path / "etf_market_daily.parquet")
    frame.loc[0, "close"] = 999.0
    frame.to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    receipt = verify_bundle_manifest(tmp_path, manifest)
    assert receipt["status"] == "BLOCK"
    assert any("table_mismatch:etf_market_daily" in issue for issue in receipt["issues"])


def test_bundle_manifest_requires_core_tables(tmp_path: Path) -> None:
    manifest = tmp_path / "bundle_manifest.yaml"
    manifest.write_text(
        yaml.safe_dump({"schema_version": "etf_data_bundle_manifest/1.0", "tables": []}),
        encoding="utf-8",
    )
    receipt = verify_bundle_manifest(tmp_path, manifest)
    assert receipt["status"] == "BLOCK"


def test_bundle_manifest_allows_audited_optional_nav_lag(tmp_path: Path) -> None:
    _write_bundle(tmp_path)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-01-05")],
            "security_code": ["510300.SH"],
            "nav": [4.05],
            "iopv": [float("nan")],
        }
    ).to_parquet(tmp_path / "nav_iopv.parquet", index=False)
    readiness = {
        "policy_version": DATASET_READINESS_POLICY,
        "target_session": "2026-01-06",
        "captured_at": "2026-01-06T20:30:00+08:00",
        "datasets": {
            "etf_market_daily": {
                "role": "core_forward",
                "required_for": ["intent", "execution", "accounting"],
                "entity_key": "security_code",
                "expected_entities": ["510300.SH"],
                "latest_date_by_entity": {"510300.SH": "2026-01-06"},
                "missing_entities": [],
                "fetch_errors": {},
                "status": "READY",
            },
            "nav_iopv": {
                "role": "optional_review",
                "required_for": ["premium_discount_review"],
                "entity_key": "security_code",
                "expected_entities": ["510300.SH"],
                "latest_date_by_entity": {"510300.SH": "2026-01-05"},
                "missing_entities": ["510300.SH"],
                "fetch_errors": {},
                "status": "LATE",
            },
        },
    }

    manifest = write_bundle_manifest(tmp_path, dataset_readiness=readiness)
    receipt = verify_bundle_manifest(tmp_path, manifest)

    assert receipt["status"] == "PASS"
    assert receipt["dataset_readiness"]["datasets"]["nav_iopv"]["status"] == "LATE"


def test_bundle_manifest_rejects_false_readiness_claim(tmp_path: Path) -> None:
    _write_bundle(tmp_path)
    readiness = {
        "policy_version": DATASET_READINESS_POLICY,
        "target_session": "2026-01-07",
        "captured_at": "2026-01-07T20:30:00+08:00",
        "datasets": {
            "etf_market_daily": {
                "role": "core_forward",
                "required_for": ["intent", "execution", "accounting"],
                "entity_key": "security_code",
                "expected_entities": ["510300.SH"],
                "latest_date_by_entity": {"510300.SH": "2026-01-06"},
                "missing_entities": ["510300.SH"],
                "fetch_errors": {},
                "status": "LATE",
            },
            "nav_iopv": {
                "role": "optional_review",
                "required_for": ["premium_discount_review"],
                "entity_key": "security_code",
                "expected_entities": ["510300.SH"],
                "latest_date_by_entity": {"510300.SH": None},
                "missing_entities": ["510300.SH"],
                "fetch_errors": {},
                "status": "LATE",
            },
        },
    }

    manifest = write_bundle_manifest(tmp_path, dataset_readiness=readiness)
    receipt = verify_bundle_manifest(tmp_path, manifest)

    assert receipt["status"] == "BLOCK"
    assert "dataset_readiness_core_not_ready:etf_market_daily" in receipt["issues"]


def test_data_governance_signoff_binds_verified_bundle_and_is_immutable(tmp_path: Path) -> None:
    _write_bundle(tmp_path)
    manifest = write_bundle_manifest(tmp_path, source_provider="test", source_version="1")
    record = build_data_governance_signoff(
        tmp_path,
        manifest=manifest,
        data_approver="data-owner",
        quality_approver="quality-owner",
        authorization_reference="DATA-GOV-123",
        pit_statement="known_at_trade_time",
        purpose="admission review",
        effective_at="2026-08-01T00:00:00+08:00",
    )
    output = persist_data_governance_signoff(record, tmp_path / "signoffs")
    assert output.exists()
    assert record.bundle_manifest_sha256
    assert record.status == "SIGNED"
    assert persist_data_governance_signoff(record, tmp_path / "signoffs") == output


def test_data_governance_signoff_rejects_pending_authorization(tmp_path: Path) -> None:
    _write_bundle(tmp_path)
    manifest = write_bundle_manifest(tmp_path)
    with pytest.raises(ValueError, match="authorization_reference cannot be pending"):
        build_data_governance_signoff(
            tmp_path,
            manifest=manifest,
            data_approver="data-owner",
            quality_approver="quality-owner",
            authorization_reference="pending",
            pit_statement="known_at_trade_time",
            purpose="admission review",
            effective_at="2026-08-01T00:00:00+08:00",
        )
