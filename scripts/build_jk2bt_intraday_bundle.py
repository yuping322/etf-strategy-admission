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
from datetime import time as dt_time
from pathlib import Path

import numpy as np
import pandas as pd

from etf_strategy_admission.data.bundle import write_bundle_manifest

DEFAULT_SOURCE_VERSION = "etf-minute-raw+resample-30m-session-v2"
DEFAULT_PROVIDER = "jk2bt_quantsplaybook_minute"

MORNING_START = dt_time(9, 30)
MORNING_END = dt_time(11, 30)
AFTERNOON_START = dt_time(13, 0)
AFTERNOON_END = dt_time(15, 0)


def align_a_share_session_bar_start(
    timestamps: pd.Series,
    *,
    bar_minutes: int = 30,
) -> pd.Series:
    """Map intraday timestamps onto standard Chinese A-share session bar-start buckets.

    For ``bar_minutes=30`` each trading day produces exactly 8 standard buckets:
    morning ``09:30, 10:00, 10:30, 11:00`` (clamping ``11:30`` into ``11:00``)
    and afternoon ``13:00, 13:30, 14:00, 14:30`` (clamping ``15:00`` into ``14:30``).
    Timestamps outside continuous trading hours return ``NaT``.
    """
    if bar_minutes <= 0 or 120 % bar_minutes != 0:
        raise ValueError(f"bar_minutes must evenly divide 120-minute session: {bar_minutes}")
    max_bucket_idx = (120 // bar_minutes) - 1
    ts = pd.to_datetime(timestamps, errors="coerce")
    bar_start = pd.Series(pd.NaT, index=ts.index, dtype="datetime64[ns]")
    valid = ts.notna()
    if not valid.any():
        return bar_start

    times = ts.dt.time
    session_date = ts.dt.normalize()

    morning_mask = valid & (times >= MORNING_START) & (times <= MORNING_END)
    if morning_mask.any():
        m_anchor = session_date.loc[morning_mask] + pd.Timedelta(hours=9, minutes=30)
        m_offset = (ts.loc[morning_mask] - m_anchor).dt.total_seconds() // 60
        m_bucket = np.minimum((m_offset // bar_minutes).astype(int), max_bucket_idx)
        bar_start.loc[morning_mask] = m_anchor + pd.to_timedelta(m_bucket * bar_minutes, unit="m")

    afternoon_mask = valid & (times >= AFTERNOON_START) & (times <= AFTERNOON_END)
    if afternoon_mask.any():
        a_anchor = session_date.loc[afternoon_mask] + pd.Timedelta(hours=13, minutes=0)
        a_offset = (ts.loc[afternoon_mask] - a_anchor).dt.total_seconds() // 60
        a_bucket = np.minimum((a_offset // bar_minutes).astype(int), max_bucket_idx)
        bar_start.loc[afternoon_mask] = a_anchor + pd.to_timedelta(
            a_bucket * bar_minutes, unit="m"
        )

    return bar_start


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

    # Align bars to the 8 standard Chinese A-share 30-minute session buckets:
    # morning 09:30, 10:00, 10:30, 11:00 and afternoon 13:00, 13:30, 14:00, 14:30.
    frame = frame.sort_values(["code", "trade_time"], kind="mergesort")
    frame["bar_start"] = align_a_share_session_bar_start(frame["trade_time"], bar_minutes=30)
    frame = frame.dropna(subset=["bar_start"])
    if frame.empty:
        raise ValueError("minute source produced no 30-minute bars within trading sessions")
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
