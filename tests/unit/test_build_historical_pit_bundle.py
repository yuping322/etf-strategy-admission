from __future__ import annotations

import hashlib
import importlib
import json
import shutil
from pathlib import Path

import pandas as pd
import pytest
import yaml

from etf_strategy_admission.automated_governance import build_data_technical_policy
from etf_strategy_admission.data.bundle import verify_bundle_manifest, write_bundle_manifest


def test_historical_pit_bundle_preserves_capture_and_models_publication(
    tmp_path: Path, monkeypatch: object
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    module = importlib.import_module("build_historical_pit_bundle")
    source = tmp_path / "source"
    source.mkdir()
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "listing_date": ["2012-01-01"],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["CSI300"],
            "clone_group_id": ["510300.SH"],
        }
    ).to_parquet(source / "instrument_master.parquet", index=False)
    captured_at = pd.Timestamp("2026-08-17 20:30:07", tz="Asia/Shanghai")
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-07-10")],
            "security_code": ["510300.SH"],
            "open": [4.1],
            "close": [4.2],
            "amount": [100.0],
            "known_at": [captured_at],
        }
    ).to_parquet(source / "etf_market_daily.parquet", index=False)
    write_bundle_manifest(
        source,
        source_provider="tencent_fqkline",
        source_version="capture/v1",
        bundle_id="source_bundle",
        known_at_policy="operational_capture/v1",
    )
    destination = tmp_path / "engineering"

    result = module.build_historical_pit_bundle(source, destination)

    assert result == destination
    assert verify_bundle_manifest(destination)["status"] == "PASS"
    market = pd.read_parquet(destination / "etf_market_daily.parquet")
    assert market["captured_at"].iloc[0] == captured_at
    assert market["known_at"].iloc[0] == pd.Timestamp(
        "2026-07-10 20:30", tz="Asia/Shanghai"
    )
    assert market["known_at_source"].iloc[0] == module.PUBLICATION_POLICY
    assert market["data_use_scope"].iloc[0] == module.USE_SCOPE
    evidence_path = destination / "pit_reconstruction.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["late_operational_capture_row_count"] == 1
    assert evidence["late_operational_capture_sessions"] == ["2026-07-10"]
    manifest = yaml.safe_load((destination / "bundle_manifest.yaml").read_text(encoding="utf-8"))
    evidence_sha256 = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    assert f"evidence_sha256={evidence_sha256}" in manifest["source_version"]
    assert module.USE_SCOPE in manifest["known_at_policy"]
    policy = build_data_technical_policy(destination)
    assert policy["technical_status"] == "BLOCK"
    assert "engineering_reconstruction_not_forward_eligible" in policy["hard_blocks"]
    malformed_destination = tmp_path / "malformed-engineering"
    shutil.copytree(destination, malformed_destination)
    (malformed_destination / "pit_reconstruction.json").write_text("[]", encoding="utf-8")
    malformed_policy = build_data_technical_policy(malformed_destination)
    assert malformed_policy["technical_status"] == "BLOCK"
    assert "pit_reconstruction_metadata_invalid" in malformed_policy["hard_blocks"]
    with pytest.raises(FileExistsError, match="immutable bundle"):
        module.build_historical_pit_bundle(source, destination)
