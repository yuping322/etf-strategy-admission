from __future__ import annotations

from pathlib import Path

import pytest

from etf_strategy_admission.data.source_adapters import load_source_config


def test_repository_source_config_is_credential_free() -> None:
    root = Path(__file__).parents[2]
    config = load_source_config(root / "config" / "data_sources.yaml")
    assert {item["source_id"] for item in config["sources"]} == {
        "tencent_fqkline",
        "eastmoney_kline",
        "eastmoney_nav",
        "eastmoney_corporate_actions",
        "purchased_export",
    }


def test_source_config_rejects_embedded_credentials(tmp_path: Path) -> None:
    path = tmp_path / "sources.yaml"
    path.write_text(
        "schema_version: etf_data_sources/1.0\nsources:\n"
        "  - source_id: x\n    adapter: x\n    endpoint: https://example.test\n    token: secret\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="secrets"):
        load_source_config(path)
