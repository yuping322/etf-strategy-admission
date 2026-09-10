from __future__ import annotations

import importlib.util
import json
from argparse import Namespace
from pathlib import Path

import pandas as pd
import pytest


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_intraday_source_input_is_immutable(tmp_path: Path) -> None:
    script = Path(__file__).parents[2] / "scripts" / "build_jk2bt_source_intraday_input.py"
    module = _load_module(script, "build_source_intraday_input")
    source = tmp_path / "minute.parquet"
    pd.DataFrame(
        {
            "trade_time": pd.to_datetime(["2026-01-02 09:30", "2026-01-02 09:31"]),
            "code": ["510300.SH", "510300.SH"],
            "open": [4.0, 4.01],
            "high": [4.02, 4.03],
            "low": [3.99, 4.00],
            "close": [4.01, 4.02],
            "volume": [100.0, 120.0],
            "amount": [401.0, 482.4],
        }
    ).to_parquet(source, index=False)
    output = tmp_path / "input"
    result = module.build_source_input(
        source_table=source,
        output=output,
        start="2026-01-02",
        end="2026-01-02",
        codes=["510300.XSHG"],
    )
    assert result.exists()
    manifest = json.loads((output / "source_input_manifest.json").read_text())
    assert manifest["frequency"] == "raw_intraday"
    assert manifest["security_codes"] == ["510300.XSHG"]
    assert manifest["schema_version"] == "jk2bt_source_input_intraday/1.1"
    assert manifest["timezone"] == "Asia/Shanghai"
    assert manifest["source_metadata_status"] == "pending"
    assert manifest["authorization_ref"] == "pending"
    output_with_metadata = tmp_path / "input_with_metadata"
    module.build_source_input(
        source_table=source,
        output=output_with_metadata,
        start="2026-01-02",
        end="2026-01-02",
        timezone="Asia/Shanghai",
        adjustment="qfq",
        pit_rule="known_at_trade_time",
        authorization_ref="DATA-GOV-123",
        captured_at="2026-08-01T00:00:00+08:00",
    )
    metadata_manifest = json.loads(
        (output_with_metadata / "source_input_manifest.json").read_text()
    )
    assert metadata_manifest["source_metadata_status"] == "provided"
    with pytest.raises(FileExistsError):
        module.build_source_input(
            source_table=source,
            output=output,
            start="2026-01-02",
            end="2026-01-02",
        )


def test_source_extractor_persists_intraday_preflight_block(tmp_path: Path) -> None:
    script = Path(__file__).parents[2] / "scripts" / "extract_jk2bt_source_signals.py"
    module = _load_module(script, "extract_source_signals")
    source_file = tmp_path / "strategy.txt"
    source_file.write_text("g.unit = '30m'\n", encoding="utf-8")
    input_path = tmp_path / "daily.parquet"
    pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-01-02"]),
            "security_code": ["510300.SH"],
            "open": [4.0],
            "close": [4.01],
            "amount": [100.0],
        }
    ).to_parquet(input_path, index=False)
    output = tmp_path / "evidence" / "source_signals.json"
    args = Namespace(
        source_root=tmp_path,
        strategy_file=source_file,
        input=input_path,
        output=output,
        strategy_id="test",
        start="2026-01-02",
        end="2026-01-02",
        initial_capital=1_000_000.0,
        codes=["510300.XSHG"],
        data_provider="test",
        data_version="test",
        timeout_seconds=1.0,
        frequency="30m",
    )
    payload = module._run(args)
    assert payload["execution_status"] == "BLOCK"
    assert "source_intraday_frequency_required" in payload["execution_error"]
    assert payload["missing_input_codes"] == []
    assert output.exists()


def test_source_frequency_preflight_detects_intraday_api_without_g_unit(tmp_path: Path) -> None:
    script = Path(__file__).parents[2] / "scripts" / "extract_jk2bt_source_signals.py"
    module = _load_module(script, "extract_source_frequency")
    source_file = tmp_path / "strategy.txt"
    source_file.write_text(
        "def f():\n    return attribute_history('510300.XSHG', 20, '60m', ['close'])\n",
        encoding="utf-8",
    )
    assert module._declared_source_frequency(source_file) == "60m"
