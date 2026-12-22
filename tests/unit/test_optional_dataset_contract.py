"""Contract test ensuring optional Tier-2 macro datasets stay wired across pipeline touchpoints."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pandas as pd
import yaml

from etf_strategy_admission.data.bundle import OPTIONAL_TABLES
from etf_strategy_admission.data.contracts import PLATFORM_OPTIONAL_DATASETS

REPO_ROOT = Path(__file__).resolve().parents[2]

TIER2_AKSHARE_MACRO_DATASETS = (
    "macro_bond_yield",
    "index_valuation",
    "macro_fx_usdcny",
)


def test_tier2_macro_datasets_wired_end_to_end() -> None:
    """Every Tier-2 AkShare macro dataset must be registered in all 8 pipeline touchpoints."""
    catalog_path = REPO_ROOT / "config" / "data_catalog.yaml"
    catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    catalog_names = {entry["logical_name"] for entry in catalog.get("datasets", [])}

    src_root = REPO_ROOT / "src" / "etf_strategy_admission"
    provider_src = (src_root / "data" / "parquet_provider.py").read_text(encoding="utf-8")
    backtest_src = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted((src_root / "research" / "backtest").rglob("*.py"))
    )
    daily_paper_src = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted((src_root / "runtime" / "paper").rglob("*.py"))
    )
    updater_src = (REPO_ROOT / "scripts" / "update_tencent_etf_bundle.py").read_text(
        encoding="utf-8"
    )
    gha_sh = (REPO_ROOT / "tools" / "run_gha_combo_paper.sh").read_text(encoding="utf-8")

    for name in TIER2_AKSHARE_MACRO_DATASETS:
        assert name in catalog_names, f"{name} missing from config/data_catalog.yaml"
        assert name in OPTIONAL_TABLES, f"{name} missing from data/bundle.py OPTIONAL_TABLES"
        assert (
            name in PLATFORM_OPTIONAL_DATASETS
        ), f"{name} missing from data/contracts.py PLATFORM_OPTIONAL_DATASETS"
        assert f'"{name}"' in provider_src, f"{name} missing from data/parquet_provider.py"
        assert f'"{name}"' in backtest_src, f"{name} missing from portfolio/backtest.py"
        assert f'"{name}"' in daily_paper_src, f"{name} missing from daily_paper.py"
        assert f'"{name}"' in updater_src, (
            f"{name} missing from scripts/update_tencent_etf_bundle.py"
        )
        assert f"{name}.parquet" in gha_sh, (
            f"{name}.parquet missing from tools/run_gha_combo_paper.sh"
        )


def test_v264_new_profiles_and_dashboard_script(tmp_path: Path) -> None:
    """Merged v2/v3 profiles and scripts/summarize_paper_combos.py must load cleanly."""
    for rel in (
        "strategies/etf_momentum_rsrs/profiles/dampened_rsrs_weekly_v3.yaml",
        "strategies/etf_dual_ma_gated/profiles/dual_ma_mmf_park_v2.yaml",
    ):
        doc = yaml.safe_load((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert doc["schema_version"] == "etf_strategy_profile/1.0"

    spec = importlib.util.spec_from_file_location(
        "summarize_paper_combos",
        REPO_ROOT / "scripts" / "summarize_paper_combos.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    catalog_path = REPO_ROOT / "config" / "instrument_catalog.yaml"
    sleeve_map = mod.load_sleeve_map(catalog_path)
    assert sleeve_map["513100.SH"] == "qdii_global"
    assert sleeve_map["511010.SH"] == "bond"
    assert sleeve_map["511880.SH"] == "cash_mmf"

    run_dir = tmp_path / "combo_demo"
    run_dir.mkdir()
    dates = pd.date_range("2024-01-02", periods=30, freq="B")
    pd.DataFrame(
        {
            "trade_date": dates,
            "nav": [1_000_000.0 * (1.001**i) for i in range(30)],
            "gross_turnover": [0.02] * 30,
        }
    ).to_parquet(run_dir / "daily_portfolio_pnl.parquet", index=False)
    # Include only first 15 dates in holdings so remaining 15 full-cash days count as cash_mmf.
    pd.DataFrame(
        {
            "trade_date": dates[:15],
            "security_code": ["511010.SH"] * 15,
            "weight": [0.5] * 15,
        }
    ).to_parquet(run_dir / "holdings.parquet", index=False)

    # Add a 1-session combo to ensure render_markdown does not crash on < 2 sessions.
    one_dir = tmp_path / "combo_one"
    one_dir.mkdir()
    pd.DataFrame(
        {"trade_date": dates[:1], "nav": [1_000_000.0], "gross_turnover": [0.0]}
    ).to_parquet(one_dir / "daily_portfolio_pnl.parquet", index=False)

    dash = mod.build_dashboard(tmp_path, catalog_path=catalog_path)
    assert len(dash["combos"]) == 2
    by_name = {c["combo"]: c for c in dash["combos"]}
    assert by_name["combo_demo"]["cagr"] > 0.0
    assert by_name["combo_demo"]["asset_mix"]["bond"] == 0.25
    assert by_name["combo_demo"]["asset_mix"]["cash_mmf"] == 0.75
    assert by_name["combo_one"]["cagr"] is None
    md = mod.render_markdown(dash)
    assert "`combo_demo`" in md
    assert "`combo_one`" in md
