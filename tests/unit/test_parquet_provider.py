from __future__ import annotations

from pathlib import Path

import pandas as pd

from etf_strategy_admission.data.parquet_provider import ParquetETFProvider


def test_parquet_provider_reads_external_bundle(tmp_path: Path) -> None:
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "listing_date": ["2015-01-01"],
            "delisting_date": [None],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["CSI300"],
            "clone_group_id": ["CSI300"],
        }
    ).to_parquet(tmp_path / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-02", periods=2, freq="B"),
            "security_code": ["510300.SH", "510300.SH"],
            "open": [4.0, 4.1],
            "close": [4.0, 4.1],
            "amount": [1000.0, 1000.0],
        }
    ).to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    provider = ParquetETFProvider(tmp_path)
    assert len(provider.prices("2026-01-02", "2026-01-05")) == 2
    assert provider.snapshot()["provider_id"] == "parquet_bundle"


def test_parquet_provider_loads_catalogued_extra_dataset(tmp_path: Path) -> None:
    pd.DataFrame(
        {
            "trade_date": ["2026-01-02", "2026-01-05"],
            "security_code": ["510300.SH", "510300.SH"],
            "nav": [4.0, 4.1],
            "iopv": [4.01, 4.11],
        }
    ).to_parquet(tmp_path / "nav_iopv.parquet", index=False)
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "listing_date": ["2015-01-01"],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["CSI300"],
            "clone_group_id": ["CSI300"],
        }
    ).to_parquet(tmp_path / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": ["2026-01-02"],
            "security_code": ["510300.SH"],
            "open": [4.0],
            "close": [4.0],
            "amount": [1000.0],
        }
    ).to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    provider = ParquetETFProvider(tmp_path)
    frame = provider.dataset("etf_nav_iopv", "2026-01-02", "2026-01-05")
    assert frame is not None
    assert frame["iopv"].tolist() == [4.01, 4.11]
