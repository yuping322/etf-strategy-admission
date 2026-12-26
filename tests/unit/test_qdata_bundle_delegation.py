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


def test_discover_strategy_registry_fails_closed_on_missing_explicit_root(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does_not_exist"
    with pytest.raises(FileNotFoundError, match="strategy_root directory not found"):
        discover_strategy_registry(tmp_path, pd.DataFrame(), strategy_root=missing)
