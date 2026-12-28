"""Verify transitional ETF/macro scripts support --engine qdata delegation cleanly."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.core.parsing import resolve_data_engine
from etf_strategy_admission.registry import discover_strategy_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_all_three_transitional_scripts_expose_engine_flag() -> None:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    src_path = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing_pp}" if existing_pp else src_path
    for name in (
        "fetch_tencent_etf_bundle.py",
        "update_tencent_etf_bundle.py",
        "fetch_macro_datasets_akshare.py",
    ):
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / name), "--help"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert res.returncode == 0, f"{name} --help failed: {res.stderr}"
        assert "--engine" in res.stdout, f"{name} missing --engine option"
        assert "qdata" in res.stdout


def test_resolve_data_engine_respects_env_cli_precedence_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ETF_ADMISSION_DATA_ENGINE", "legacy")
    assert resolve_data_engine(None, qdata_available=True) == "legacy"
    assert resolve_data_engine("qdata", qdata_available=False) == "qdata"
    assert resolve_data_engine("auto", qdata_available=True) == "qdata"
    assert resolve_data_engine("auto", qdata_available=False) == "legacy"

    monkeypatch.setenv("ETF_ADMISSION_DATA_ENGINE", "qdata")
    assert resolve_data_engine(None, qdata_available=False) == "qdata"
    assert resolve_data_engine("legacy", qdata_available=True) == "legacy"

    monkeypatch.setenv("ETF_ADMISSION_DATA_ENGINE", "bogus_engine")
    with pytest.raises(ValueError, match="Unsupported data engine"):
        resolve_data_engine(None)

    monkeypatch.delenv("ETF_ADMISSION_DATA_ENGINE", raising=False)
    assert resolve_data_engine(None, default="qdata", qdata_available=False) == "qdata"
    monkeypatch.setenv("ETF_ADMISSION_DATA_ENGINE", "   ")
    assert resolve_data_engine(None, default="qdata", qdata_available=False) == "qdata"
    monkeypatch.setenv("ETF_ADMISSION_DATA_ENGINE", " LEGACY ")
    assert resolve_data_engine(None, default="qdata", qdata_available=True) == "legacy"
    with pytest.raises(ValueError, match="Unsupported default data engine"):
        resolve_data_engine(None, default="bogus_default")



def test_discover_strategy_registry_fails_closed_on_missing_explicit_root(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does_not_exist"
    with pytest.raises(FileNotFoundError, match="strategy_root directory not found"):
        discover_strategy_registry(tmp_path, pd.DataFrame(), strategy_root=missing)


def test_v1_is_not_selected_as_v2(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setitem(sys.modules, "qdata", SimpleNamespace(__version__="1.0.1"))
    assert resolve_data_engine("auto") == "legacy"
    with pytest.raises(RuntimeError, match="qdata v2"):
        resolve_data_engine("qdata")


def test_v2_offline_export_accepted_by_admission(tmp_path):
    import json

    pytest.importorskip("qdata", minversion="2.0")
    from qdata.export.etf_bundle import export_etf_pit_bundle
    from qdata.providers.eastmoney import EastMoneyMarketProvider
    from qdata.providers.tencent import TencentQuoteProvider

    from etf_strategy_admission.data.bundle import verify_bundle_manifest

    assert resolve_data_engine("auto") == "qdata"

    def fake(url, params):
        code = params["param"].split(",")[0]
        key = "hfqday" if params["param"].endswith(",hfq") else "day"
        data = [
            ["2026-01-05", "3.5", "3.6", "3.65", "3.48", "1000"],
            ["2026-01-06", "3.6", "3.68", "3.72", "3.56", "1200"],
        ]
        return 200, json.dumps({"data": {code: {key: data}}}).encode()

    root = tmp_path / "bundle"
    export_etf_pit_bundle(
        root,
        symbols=["510300.SH"],
        start="2026-01-05",
        end="2026-01-06",
        skip_nav=True,
        tencent_provider=TencentQuoteProvider(http_get=fake),
        eastmoney_provider=EastMoneyMarketProvider(http_get=lambda u, p: (200, b"{}")),
    )
    assert verify_bundle_manifest(root)["status"] == "PASS"
    market = pd.read_parquet(root / "etf_market_daily.parquet")
    assert market["close"].tolist() == pytest.approx([3.6, 3.68])


def test_resolve_data_engine_handles_non_string_qdata_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-string or None qdata.__version__ must not crash with AttributeError."""
    from types import SimpleNamespace

    from etf_strategy_admission.core.parsing import resolve_data_engine

    monkeypatch.setattr(
        "etf_strategy_admission.core.parsing.importlib.import_module",
        lambda name: SimpleNamespace(__version__=None),
    )
    assert resolve_data_engine("auto") == "legacy"
    with pytest.raises(RuntimeError, match="qdata v2 required"):
        resolve_data_engine("qdata")
