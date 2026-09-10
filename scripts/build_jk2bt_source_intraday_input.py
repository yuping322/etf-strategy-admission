#!/usr/bin/env python3
"""Build an immutable JK2BT source input from a frozen minute table.

This is a data-machine utility.  It does not run admission and never fills
missing bars.  The resulting table keeps raw intraday timestamps so the source
extractor can resample them to the strategy-declared ``g.unit`` while retaining
an auditable source hash and per-security coverage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

import pandas as pd


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _normalize_code(code: str) -> str:
    normalized = str(code).strip().upper()
    if "." not in normalized:
        raise ValueError(f"security code must include exchange suffix: {code}")
    bare, exchange = normalized.split(".", maxsplit=1)
    exchange_name = {"SH": "XSHG", "SZ": "XSHE"}.get(exchange, exchange)
    if exchange_name not in {"XSHG", "XSHE"} or not bare.isdigit():
        raise ValueError(f"unsupported security code: {code}")
    return f"{bare}.{exchange_name}"


def build_source_input(
    *,
    source_table: Path | list[Path],
    output: Path,
    start: str,
    end: str,
    codes: list[str] | None = None,
    source_provider: str = "jk2bt_quantsplaybook_minute",
    source_version: str = "minute-raw-source-input-v1",
    timezone: str = "Asia/Shanghai",
    adjustment: str = "source_declared",
    pit_rule: str = "source_declared",
    authorization_ref: str = "pending",
    captured_at: str | None = None,
) -> Path:
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f"refusing to overwrite non-empty output: {output}")
    source_tables = [source_table] if isinstance(source_table, Path) else list(source_table)
    for table in source_tables:
        if not table.exists():
            raise FileNotFoundError(f"minute source table does not exist: {table}")
    frame = pd.concat([pd.read_parquet(table) for table in source_tables], ignore_index=True)
    required = {"trade_time", "code", "open", "high", "low", "close", "volume", "amount"}
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"minute source missing columns: {missing}")
    frame = frame.copy()
    frame["trade_time"] = pd.to_datetime(frame["trade_time"], errors="coerce")
    frame["security_code"] = frame["code"].map(_normalize_code)
    frame = frame.dropna(subset=["trade_time", "security_code"])
    frame = frame.loc[
        frame["trade_time"].between(
            pd.Timestamp(start),
            pd.Timestamp(end) + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1),
        )
    ]
    requested = {_normalize_code(code) for code in codes or []}
    if requested:
        frame = frame.loc[frame["security_code"].isin(requested)]
    if frame.empty:
        raise ValueError("minute source has no rows for requested date/code range")
    result = frame.rename(columns={"trade_time": "trade_date"})[
        ["trade_date", "security_code", "open", "high", "low", "close", "volume", "amount"]
    ].sort_values(["trade_date", "security_code"])
    output.mkdir(parents=True, exist_ok=True)
    data_path = output / "source_input.parquet"
    temporary = output / ".source_input.parquet.writing"
    result.to_parquet(temporary, index=False)
    os.replace(temporary, data_path)
    manifest = {
        "schema_version": "jk2bt_source_input_intraday/1.1",
        "source_provider": source_provider,
        "source_version": source_version,
        "source_tables": [str(table) for table in source_tables],
        "source_table_sha256": {str(table): _sha256(table) for table in source_tables},
        "start": start,
        "end": end,
        "security_codes": sorted(result["security_code"].unique().tolist()),
        "row_count": int(len(result)),
        "rows_by_security": {
            str(code): int(len(group)) for code, group in result.groupby("security_code")
        },
        "data_sha256": _sha256(data_path),
        "frequency": "raw_intraday",
        "timezone": timezone,
        "adjustment": adjustment,
        "pit_rule": pit_rule,
        "authorization_ref": authorization_ref,
        "captured_at": captured_at,
        "source_metadata_status": (
            "provided"
            if (
                authorization_ref.strip().lower() != "pending"
                and timezone.strip()
                and adjustment.strip().lower() != "source_declared"
                and pit_rule.strip().lower() != "source_declared"
                and captured_at
            )
            else "pending"
        ),
        "columns": list(result.columns),
    }
    (output / "source_input_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    return data_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-table", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", default="2013-01-01")
    parser.add_argument("--end", default="2026-12-31")
    parser.add_argument("--codes", nargs="+", default=None)
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--adjustment", default="source_declared")
    parser.add_argument("--pit-rule", default="source_declared")
    parser.add_argument(
        "--authorization-ref",
        default="pending",
        help="immutable data-license or authorization reference; pending is fail-closed metadata",
    )
    parser.add_argument("--captured-at", default=None)
    args = parser.parse_args()
    path = build_source_input(
        source_table=args.source_table,
        output=args.output,
        start=args.start,
        end=args.end,
        codes=args.codes,
        timezone=args.timezone,
        adjustment=args.adjustment,
        pit_rule=args.pit_rule,
        authorization_ref=args.authorization_ref,
        captured_at=args.captured_at,
    )
    print(json.dumps({"output": str(path), "status": "PASS"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
