#!/usr/bin/env python3
"""Fetch optional Tier-2 macro datasets (macro_bond_yield & index_valuation) via AkShare.

Outputs Parquet files conforming to `config/data_catalog.yaml` in `etf-strategy-admission`:
  - macro_bond_yield.parquet: trade_date, cn_10y, us_10y, known_at
  - index_valuation.parquet:  trade_date, index_code, pe_ttm, known_at

Usage:
  python3 fetch_macro_datasets_akshare.py --output-dir /path/to/pit_bundle
"""

from __future__ import annotations

import argparse
from pathlib import Path

import akshare as ak
import pandas as pd


def fetch_macro_bond_yield(start_date: str = "20150101") -> pd.DataFrame:
    """Fetch China & US 10Y sovereign bond yields via AkShare (`bond_zh_us_rate`)."""
    raw = ak.bond_zh_us_rate(start_date=start_date)
    date_col = next((c for c in raw.columns if "日期" in str(c)), raw.columns[0])
    cn_col = next((c for c in raw.columns if "中国国债收益率10年" in str(c)), None)
    us_col = next((c for c in raw.columns if "美国国债收益率10年" in str(c)), None)
    if cn_col is None or us_col is None:
        raise RuntimeError(f"Unexpected columns from ak.bond_zh_us_rate: {list(raw.columns)}")

    df = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(raw[date_col]),
            "cn_10y": pd.to_numeric(raw[cn_col], errors="coerce"),
            "us_10y": pd.to_numeric(raw[us_col], errors="coerce"),
        }
    )
    df = df.dropna(subset=["trade_date"]).sort_values("trade_date").drop_duplicates("trade_date", keep="last")
    # Forward-fill holiday mismatches between CN and US bond calendars (strictly causal)
    df["cn_10y"] = df["cn_10y"].ffill()
    df["us_10y"] = df["us_10y"].ffill()
    df = df.dropna(subset=["cn_10y", "us_10y"]).reset_index(drop=True)
    # Mark known_at conservatively at T+1 08:00+08:00 (US 10Y closes after CN market close)
    df["known_at"] = (df["trade_date"] + pd.Timedelta(days=1)).dt.strftime("%Y-%m-%d 08:00:00+08:00")
    df["known_at"] = pd.to_datetime(df["known_at"])
    return df


def fetch_index_valuation(symbol: str = "沪深300", index_code: str = "000300.SH") -> pd.DataFrame:
    """Fetch CSI 300 daily PE-TTM via AkShare (`stock_index_pe_lg`)."""
    raw = ak.stock_index_pe_lg(symbol=symbol)
    date_col = next((c for c in raw.columns if "日期" in str(c)), raw.columns[0])
    pe_col = next(
        (c for c in raw.columns if "滚动市盈率" in str(c) or "市盈率" in str(c)),
        None,
    )
    if pe_col is None:
        raise RuntimeError(f"Unexpected columns from ak.stock_index_pe_lg: {list(raw.columns)}")

    df = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(raw[date_col]),
            "index_code": index_code,
            "pe_ttm": pd.to_numeric(raw[pe_col], errors="coerce"),
        }
    )
    df = (
        df.dropna(subset=["trade_date", "pe_ttm"])
        .loc[lambda d: (d["pe_ttm"] > 3.0) & (d["pe_ttm"] < 150.0)]
        .sort_values("trade_date")
        .drop_duplicates("trade_date", keep="last")
        .reset_index(drop=True)
    )
    df["known_at"] = df["trade_date"].dt.strftime("%Y-%m-%d 18:00:00+08:00")
    df["known_at"] = pd.to_datetime(df["known_at"])
    return df


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Tier-2 macro Parquet datasets via AkShare.")
    parser.add_argument("--output-dir", type=Path, required=True, help="Target PIT bundle directory.")
    parser.add_argument("--start-date", type=str, default="20150101", help="Start date (YYYYMMDD).")
    args = parser.parse_args()

    args.output_dir.mkdir(parents=True, exist_ok=True)
    bond_df = fetch_macro_bond_yield(start_date=args.start_date)
    bond_path = args.output_dir / "macro_bond_yield.parquet"
    bond_df.to_parquet(bond_path, index=False)
    print(f"Saved {len(bond_df)} rows to {bond_path}")

    val_df = fetch_index_valuation()
    val_path = args.output_dir / "index_valuation.parquet"
    val_df.to_parquet(val_path, index=False)
    print(f"Saved {len(val_df)} rows to {val_path}")


if __name__ == "__main__":
    main()
