"""Regression tests for macro dataset manifest, provider loading, PIT known_at, and PE-TTM."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pandas as pd

from etf_strategy_admission.data.bundle import (
    OPTIONAL_TABLES,
    verify_bundle_manifest,
    write_bundle_manifest,
)
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.runner import _parse_known_at_utc

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_macro_fetcher_module():
    spec = importlib.util.spec_from_file_location(
        "fetch_macro_datasets_akshare",
        REPO_ROOT / "scripts" / "fetch_macro_datasets_akshare.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bundle_manifest_and_provider_support_macro_datasets(tmp_path: Path) -> None:
    """macro_bond_yield and index_valuation must pass manifest verification and load cleanly."""
    assert "macro_bond_yield" in OPTIONAL_TABLES
    assert "index_valuation" in OPTIONAL_TABLES

    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2012-05-28",
                "asset_type": "etf",
                "product_type": "domestic_equity",
                "currency": "CNY",
                "sleeve": "a_broad",
                "tracking_index_id": "csi300",
                "clone_group_id": "csi300",
                "settlement_cycle": "T+1",
                "cross_border": False,
                "cash_equivalent": False,
            }
        ]
    )
    dates = pd.date_range("2024-01-02", periods=5, freq="B")
    prices = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "510300.SH",
            "open": [3.50, 3.52, 3.55, 3.54, 3.58],
            "high": [3.55, 3.56, 3.58, 3.57, 3.60],
            "low": [3.48, 3.50, 3.52, 3.51, 3.55],
            "close": [3.52, 3.54, 3.56, 3.55, 3.59],
            "volume": [100000.0] * 5,
            "amount": [350000.0] * 5,
            "adj_factor": [1.0] * 5,
            "paused": [False] * 5,
        }
    )
    macro_bond = pd.DataFrame(
        {
            "trade_date": dates,
            "cn_10y": [2.55, 2.54, 2.53, 2.52, 2.51],
            "us_10y": [3.95, 3.96, 3.97, 3.98, 3.99],
            "known_at": pd.to_datetime(
                (dates + pd.Timedelta(days=1)).strftime("%Y-%m-%d 08:00:00+08:00")
            ),
        }
    )
    index_val = pd.DataFrame(
        {
            "trade_date": dates,
            "index_code": "000300.SH",
            "pe_ttm": [11.5, 11.6, 11.7, 11.65, 11.8],
            "known_at": pd.to_datetime(dates.strftime("%Y-%m-%d 18:00:00+08:00")),
        }
    )

    instruments.to_parquet(tmp_path / "instrument_master.parquet", index=False)
    prices.to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    macro_bond.to_parquet(tmp_path / "macro_bond_yield.parquet", index=False)
    index_val.to_parquet(tmp_path / "index_valuation.parquet", index=False)

    write_bundle_manifest(tmp_path, source_provider="test", price_basis="raw_with_adj_factor")
    receipt = verify_bundle_manifest(tmp_path)
    assert receipt["status"] == "PASS", receipt

    provider = ParquetETFProvider(tmp_path, require_manifest=True)
    loaded_bond = provider.dataset("macro_bond_yield", "2024-01-02", "2024-01-08")
    loaded_val = provider.dataset("index_valuation", "2024-01-02", "2024-01-08")
    assert loaded_bond is not None and len(loaded_bond) == 5
    assert loaded_val is not None and len(loaded_val) == 5


def test_select_pe_ttm_column_prefers_exact_weighted_rolling_pe() -> None:
    """Must select weighted '滚动市盈率' rather than earlier '等权静态市盈率'."""
    mod = _load_macro_fetcher_module()
    lg_cols = [
        "日期",
        "指数",
        "等权静态市盈率",
        "静态市盈率",
        "静态市盈率中位数",
        "等权滚动市盈率",
        "滚动市盈率",
        "滚动市盈率中位数",
    ]
    assert mod.select_pe_ttm_column(lg_cols) == "滚动市盈率"


def test_expand_monthly_valuation_to_daily_is_strictly_causal() -> None:
    """Daily expanded PE-TTM scales strictly from prior snapshot without future lookahead."""
    mod = _load_macro_fetcher_module()
    val_monthly = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2024-01-02", "2024-01-05"]),
            "index_code": ["000300.SH", "000300.SH"],
            "pe_ttm": [10.0, 20.0],
        }
    )
    etf_daily = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(
                ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
            ),
            "security_code": ["510300.SH"] * 4,
            "close": [1.00, 1.10, 1.20, 1.20],
            "adj_factor": [1.0] * 4,
        }
    )
    daily = mod.expand_monthly_valuation_to_daily(val_monthly, etf_daily)
    assert len(daily) == 4
    # Day 0..2 must use Jan 2 snapshot (10.0) scaled by close ratio, never peeking at Jan 5 (20.0)
    assert abs(float(daily.iloc[0]["pe_ttm"]) - 10.0) < 1e-9
    assert abs(float(daily.iloc[1]["pe_ttm"]) - 11.0) < 1e-9
    assert abs(float(daily.iloc[2]["pe_ttm"]) - 12.0) < 1e-9
    assert abs(float(daily.iloc[3]["pe_ttm"]) - 20.0) < 1e-9


def test_trade_date_known_at_utc_cutoff_excludes_future_release() -> None:
    """Rows dated T with known_at = T+1 08:00+08:00 must be excluded at T 16:00+08:00."""
    dates = pd.date_range("2024-01-02", periods=3, freq="B")
    known_at = pd.to_datetime((dates + pd.Timedelta(days=1)).strftime("%Y-%m-%d 08:00:00+08:00"))
    known_utc = _parse_known_at_utc(pd.Series(known_at))
    cutoff_utc = pd.Timestamp("2024-01-04 16:00:00+08:00").tz_convert("UTC")
    visible = known_utc <= cutoff_utc
    assert visible.tolist() == [True, True, False]


def test_reconstruct_clean_adj_factor_handles_duplicate_dates() -> None:
    """Duplicate trade_date rows in raw_frame must be deduplicated cleanly."""
    from etf_strategy_admission.data.fetchers.failover import reconstruct_clean_adj_factor_from_qfq

    raw = pd.DataFrame(
        {
            "trade_date": ["2024-01-02", "2024-01-02", "2024-01-03"],
            "close": [1.00, 1.01, 1.02],
        }
    )
    qfq = pd.DataFrame(
        {
            "trade_date": ["2024-01-02", "2024-01-03"],
            "close": [1.01, 1.02],
        }
    )
    out = reconstruct_clean_adj_factor_from_qfq(raw, qfq)
    assert len(out) == 2
    assert out["adj_factor"].tolist() == [1.0, 1.0]


def test_combo_d_workflow_staggered_cron_and_release_integrity() -> None:
    """COMBO D workflow must stagger cleanly after A/B/C and be in release_integrity."""
    import yaml

    wf_dir = REPO_ROOT / ".github" / "workflows"
    crons = {}
    for wf in sorted(wf_dir.glob("paper-combo-*.yml")):
        doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
        on_block = doc.get("on") or doc.get(True)
        crons[wf.name] = on_block["schedule"][0]["cron"]
    assert "paper-combo-f-all-weather-5.yml" in crons
    minutes = [int(c.split()[0]) for c in crons.values()]
    assert len(set(minutes)) == len(minutes), f"Cron minute collision: {crons}"

    spec = importlib.util.spec_from_file_location(
        "release_integrity", REPO_ROOT / "tools" / "release_integrity.py"
    )
    assert spec is not None and spec.loader is not None
    ri = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ri)
    cfg_names = {item[0] for item in ri.CONFIG_SCHEMA_SPECS}
    assert "portfolio_policy_combo_f.yaml" in cfg_names
