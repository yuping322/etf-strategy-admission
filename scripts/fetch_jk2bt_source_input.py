#!/usr/bin/env python3
"""Fetch a frozen Tencent qfq input for a JK2BT source strategy.

This data-machine utility emits the source signal input table.  It is not
imported by the admission runtime.  NAV can optionally be joined for source
strategies that call JoinQuant's ``get_extras('unit_net_value', ...)``; it is
never treated as intraday IOPV.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

import pandas as pd
from fetch_tencent_etf_bundle import fetch_daily, fetch_nav


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tencent_symbol(code: str) -> str:
    normalized = code.strip().upper()
    if "." not in normalized:
        raise ValueError(f"security code must include exchange suffix: {code}")
    bare, exchange = normalized.split(".", maxsplit=1)
    prefix = {"SH": "sh", "SZ": "sz", "XSHG": "sh", "XSHE": "sz"}.get(exchange)
    if prefix is None or not bare.isdigit():
        raise ValueError(f"unsupported ETF security code: {code}")
    return f"{prefix}{bare}"


def fetch_source_input(
    output: Path,
    *,
    codes: list[str],
    start: str,
    end: str,
    pause: float,
    with_nav: bool = False,
    nav_codes: list[str] | None = None,
) -> Path:
    if not codes:
        raise ValueError("at least one source security code is required")
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f"refusing to overwrite non-empty output: {output}")
    normalized_codes = list(dict.fromkeys(code.strip().upper() for code in codes))
    nav_code_set = set(nav_codes or normalized_codes)
    nav_code_set = {code.upper() for code in nav_code_set}
    frames: list[pd.DataFrame] = []
    for code in normalized_codes:
        frame = fetch_daily(
            _tencent_symbol(code), start, end, pause=pause, include_ohlc=True
        )
        frame.insert(1, "security_code", code)
        if with_nav and code in nav_code_set:
            nav_code = code.replace(".XSHG", ".SH").replace(".XSHE", ".SZ")
            nav = fetch_nav(nav_code, start, end, pause=pause)
            nav["security_code"] = code
            frame = frame.merge(
                nav[["trade_date", "security_code", "nav"]].rename(
                    columns={"nav": "unit_net_value"}
                ),
                on=["trade_date", "security_code"],
                how="left",
                validate="one_to_one",
            )
        frames.append(frame)
    result = pd.concat(frames, ignore_index=True).sort_values(
        ["trade_date", "security_code"]
    )
    output.mkdir(parents=True, exist_ok=True)
    data_path = output / "source_input.parquet"
    temporary = output / ".source_input.parquet.writing"
    result.to_parquet(temporary, index=False)
    os.replace(temporary, data_path)
    manifest = {
        "schema_version": "jk2bt_source_input/1.0",
        "source_provider": "tencent_fqkline",
        "source_version": (
            "qfq-day-source-input-v3+ohlc+eastmoney-nav-v2"
            if with_nav
            else "qfq-day-source-input-v2+ohlc"
        ),
        "start": start,
        "end": end,
        "security_codes": normalized_codes,
        "row_count": int(len(result)),
        "rows_by_security": {
            str(code): int(len(group)) for code, group in result.groupby("security_code")
        },
        "data_sha256": _sha256(data_path),
        "nav_included": with_nav,
        "nav_security_codes": sorted(nav_code_set) if with_nav else [],
        "columns": list(result.columns),
    }
    (output / "source_input_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    return data_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--codes", nargs="+", required=True)
    parser.add_argument("--start", default="2018-01-01")
    parser.add_argument("--end", default="2026-07-31")
    parser.add_argument("--pause", type=float, default=0.15)
    parser.add_argument(
        "--with-nav",
        action="store_true",
        help="join Eastmoney published unit NAV (not intraday IOPV)",
    )
    parser.add_argument(
        "--nav-codes",
        nargs="+",
        default=None,
        help="subset of --codes for NAV fetch; defaults to all codes",
    )
    args = parser.parse_args()
    data_path = fetch_source_input(
        args.output,
        codes=args.codes,
        start=args.start,
        end=args.end,
        pause=args.pause,
        with_nav=args.with_nav,
        nav_codes=args.nav_codes,
    )
    print(json.dumps({"output": str(data_path), "status": "PASS"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
