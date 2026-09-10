from __future__ import annotations

import json

import pytest

from scripts.normalize_jk2bt_source_signals import normalize_export


def _write_payload(tmp_path, *, status: str, captures: list[dict[str, object]]):
    path = tmp_path / "source.json"
    path.write_text(
        json.dumps({"execution_status": status, "captures": captures}), encoding="utf-8"
    )
    return path


def test_normalizer_requires_successful_source_run(tmp_path):
    source = _write_payload(tmp_path, status="BLOCK", captures=[])
    with pytest.raises(ValueError, match="execution_status"):
        normalize_export(source, initial_capital=1_000_000)


def test_normalizer_maps_exchange_and_positive_target_value(tmp_path):
    source = _write_payload(
        tmp_path,
        status="PASS",
        captures=[
            {"as_of": "2024-01-02", "security": "510300.XSHG", "target_value": 250_000},
            {"as_of": "2024-01-02", "security": "510300.XSHG", "target_value": -10},
        ],
    )
    result = normalize_export(source, initial_capital=1_000_000)
    assert result.to_dict("records") == [
        {
            "as_of_date": "2024-01-02",
            "security_code": "510300.SH",
            "target_weight": 0.25,
            "source_target_value": 250_000,
        }
    ]
