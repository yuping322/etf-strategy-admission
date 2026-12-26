"""Verify transitional ETF/macro scripts support --engine qdata delegation cleanly."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_all_three_transitional_scripts_expose_engine_flag():
    for name in (
        "fetch_tencent_etf_bundle.py",
        "update_tencent_etf_bundle.py",
        "fetch_macro_datasets_akshare.py",
    ):
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / name), "--help"],
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(REPO_ROOT / "src")},
            check=False,
        )
        assert res.returncode == 0, f"{name} --help failed: {res.stderr}"
        assert "--engine" in res.stdout, f"{name} missing --engine option"
        assert "qdata" in res.stdout
