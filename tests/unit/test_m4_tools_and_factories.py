from __future__ import annotations

import subprocess
from pathlib import Path

import pandas as pd
import pytest

from tests.factories import (
    DEFAULT_TEST_CODES,
    build_synthetic_bundle,
    load_strategy_module,
    make_request,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_no_hardcoded_user_home_paths_in_tools_or_scripts() -> None:
    offenders: list[str] = []
    for subdir in ("tools", "scripts"):
        root = REPO_ROOT / subdir
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if "/Users/yuping/" in text:
                offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == [], f"Hardcoded /Users/yuping/ paths remain in: {offenders}"


def test_tools_shell_scripts_use_etf_admission_home_default() -> None:
    for name in (
        "build_daily_release.sh",
        "install_daily_crontab.sh",
        "install_personal_forward_crontab.sh",
        "run_daily_paper_cron.sh",
        "run_personal_forward_cron.sh",
    ):
        text = (REPO_ROOT / "tools" / name).read_text(encoding="utf-8")
        assert "ETF_ADMISSION_HOME" in text, f"{name} missing ETF_ADMISSION_HOME default"


def test_run_gha_combo_paper_has_safe_rm_rf_guards() -> None:
    script = REPO_ROOT / "tools" / "run_gha_combo_paper.sh"
    text = script.read_text(encoding="utf-8")
    assert "safe_rm_rf()" in text
    assert 'rm -rf -- "$target"' in text
    # Verify bash -n syntax check passes
    proc = subprocess.run(
        ["bash", "-n", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_project_structure_doc_removes_policies_and_documents_layers() -> None:
    doc = (REPO_ROOT / "docs" / "architecture" / "PROJECT_STRUCTURE.md").read_text(
        encoding="utf-8"
    )
    assert "policies/" not in doc
    for token in (
        "core/",
        "data/",
        "admission/",
        "rules/",
        "governance/",
        "research/",
        "runtime/",
        "cli/",
        "scripts/",
        "tools/",
        ".github/workflows/",
        "instrument_master_v2.schema.md",
    ):
        assert token in doc, f"Missing {token!r} in PROJECT_STRUCTURE.md"


def test_factories_build_synthetic_bundle(tmp_path: Path) -> None:
    dates = pd.bdate_range("2025-01-02", periods=10)
    bundle = build_synthetic_bundle(
        tmp_path / "bundle",
        dates=dates,
        include_macro=True,
        include_val=True,
        include_option=True,
    )
    assert (bundle / "bundle_manifest.yaml").is_file()
    assert (bundle / "instrument_master.parquet").is_file()
    assert (bundle / "etf_market_daily.parquet").is_file()
    assert (bundle / "macro_bond_yield.parquet").is_file()
    assert (bundle / "index_valuation.parquet").is_file()
    assert (bundle / "etf_option_iv_surface.parquet").is_file()

    mkt = pd.read_parquet(bundle / "etf_market_daily.parquet")
    assert set(mkt["security_code"].unique()) == set(DEFAULT_TEST_CODES)
    assert len(mkt) == len(dates) * len(DEFAULT_TEST_CODES)


def test_factories_make_request_in_memory() -> None:
    dates = pd.bdate_range("2025-01-02", periods=5)
    universe = pd.DataFrame(
        [{"security_code": "510300.SH", "sleeve": "broad_style", "asset_type": "ETF"}]
    )
    prices = pd.DataFrame(
        [
            {
                "trade_date": dt,
                "security_code": "510300.SH",
                "open": 4.0,
                "high": 4.1,
                "low": 3.9,
                "close": 4.0,
                "amount": 1e8,
            }
            for dt in dates
        ]
    )
    req = make_request(
        strategy_id="demo_strat",
        universe=universe,
        prices=prices,
        signal_config={"window": 20},
        decision_ts=pd.Timestamp("2025-01-08"),
    )
    assert req.runtime.strategy_id == "demo_strat"
    assert req.runtime.signal_config == {"window": 20}
    assert len(req.data.universe()) == 1
    assert len(req.data.history(["510300.SH"])) == 5


def test_factories_load_strategy_module(tmp_path: Path) -> None:
    mod_file = tmp_path / "dummy_strat.py"
    mod_file.write_text("VALUE = 42\n", encoding="utf-8")
    mod = load_strategy_module(mod_file, "dummy_strat_test_mod")
    assert mod.VALUE == 42


def test_factories_make_request_requires_inputs() -> None:
    with pytest.raises(ValueError, match="universe and prices"):
        make_request(strategy_id="demo_strat")
    with pytest.raises(ValueError, match="decision_ts"):
        make_request(strategy_id="demo_strat", bundle_dir=REPO_ROOT)
