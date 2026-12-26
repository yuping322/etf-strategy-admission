"""Contract test ensuring optional Tier-2 macro datasets stay wired across pipeline touchpoints."""

from __future__ import annotations

from pathlib import Path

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
