#!/usr/bin/env python3
"""Build a versioned ETF bundle with 30-minute bars from JK2BT 1-minute data.

This is a data-machine utility.  It never runs during admission and refuses to
overwrite an existing output directory.  The base bundle must already contain
the platform core tables and any review/reference tables needed by the target
run; this utility only adds ``etf_market_intraday.parquet`` and writes a new
manifest.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

import pandas as pd

from etf_strategy_admission.data.bundle import write_bundle_manifest

DEFAULT_SOURCE_VERSION = "etf-minute-raw+resample-30m-session-v1"
DEFAULT_PROVIDER = "jk2bt_quantsplaybook_minute"


def build_bundle(
    *,
    base_bundle: Path,
    source_table: Path,
    output: Path,
    start: str,
    end: str,
    bundle_id: str,
    source_provider: str = DEFAULT_PROVIDER,
    source_version: str = DEFAULT_SOURCE_VERSION,
) -> Path:
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f"refusing to overwrite non-empty bundle: {output}")
    if not base_bundle.is_dir():
        raise FileNotFoundError(f"base bundle does not exist: {base_bundle}")
    if not source_table.exists():
        raise FileNotFoundError(f"minute source table does not exist: {source_table}")
    output.mkdir(parents=True, exist_ok=True)
    for path in sorted(base_bundle.glob("*.parquet")):
        shutil.copy2(path, output / path.name)

    frame = pd.read_parquet(source_table, columns=["trade_time", "code", "close"])
    frame["trade_time"] = pd.to_datetime(frame["trade_time"], errors="coerce")
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    frame = frame.dropna(subset=["trade_time", "close"])
    frame = frame.loc[
        frame["trade_time"].between(
            pd.Timestamp(start), pd.Timestamp(end) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
        )
    ].copy()
    if frame.empty:
        raise ValueError("minute source has no rows in requested date range")

    # Align bars to the Chinese trading sessions: 09:30, 10:00, ..., 11:30,
    # 13:00, ..., 15:00.  The source is 1-minute data; each bar uses the last
    # observed close and preserves the source's missing-bar behavior.
    frame["session_anchor"] = frame["trade_time"].dt.normalize() + pd.Timedelta(
        hours=9, minutes=30
    )
    minutes = (frame["trade_time"] - frame["session_anchor"]).dt.total_seconds() // 60
    frame["bar_start"] = frame["session_anchor"] + pd.to_timedelta(
        (minutes // 30) * 30, unit="m"
    )
    bars = (
        frame.groupby(["code", "bar_start"], as_index=False)["close"]
        .last()
        .rename(columns={"code": "security_code", "bar_start": "trade_date"})
    )
    bars["frequency"] = "30m"
    bars = bars[["trade_date", "security_code", "close", "frequency"]]
    bars = bars.sort_values(["trade_date", "security_code"]).reset_index(drop=True)
    if bars.empty:
        raise ValueError("minute source produced no 30-minute bars")
    bars.to_parquet(output / "etf_market_intraday.parquet", index=False)
    return write_bundle_manifest(
        output,
        source_provider=source_provider,
        source_version=source_version,
        bundle_id=bundle_id,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-bundle", type=Path, required=True)
    parser.add_argument("--source-table", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", default="2018-01-01")
    parser.add_argument("--end", default="2024-06-28")
    parser.add_argument("--bundle-id", required=True)
    parser.add_argument("--source-provider", default=DEFAULT_PROVIDER)
    parser.add_argument("--source-version", default=DEFAULT_SOURCE_VERSION)
    args = parser.parse_args()
    manifest = build_bundle(
        base_bundle=args.base_bundle,
        source_table=args.source_table,
        output=args.output,
        start=args.start,
        end=args.end,
        bundle_id=args.bundle_id,
        source_provider=args.source_provider,
        source_version=args.source_version,
    )
    print(manifest)


if __name__ == "__main__":
    main()
