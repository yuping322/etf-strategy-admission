#!/usr/bin/env python3
"""Normalize a successful JK2BT source export for equivalence-verify.

The input is the JSON emitted by ``extract_jk2bt_source_signals.py``.  This
utility refuses ``BLOCK``/``NO_SIGNAL`` exports and refuses duplicate
date/security keys, so an operator cannot accidentally turn a broken source
run into an equivalence input.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pandas as pd


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")


def _normalize_code(value: object) -> str:
    code = str(value).strip()
    return code.replace(".XSHG", ".SH").replace(".XSHE", ".SZ")


def normalize_export(source: Path, *, initial_capital: float) -> pd.DataFrame:
    if initial_capital <= 0:
        raise ValueError("initial_capital must be positive")
    payload = json.loads(source.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    status = payload.get("execution_status")
    if status != "PASS":
        raise ValueError(f"source export is not usable: execution_status={status!r}")
    captures = payload.get("captures")
    if not isinstance(captures, list) or not captures:
        raise ValueError("source export contains no captures")
    frame = pd.DataFrame(captures)
    required = {"as_of", "security", "target_value"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"source export missing fields: {sorted(missing)}")
    frame["as_of_date"] = pd.to_datetime(frame["as_of"], errors="coerce").dt.strftime("%Y-%m-%d")
    frame["security_code"] = frame["security"].map(_normalize_code)
    frame["source_target_value"] = pd.to_numeric(frame["target_value"], errors="coerce")
    frame = frame.dropna(subset=["as_of_date", "source_target_value"])
    frame = frame[frame["source_target_value"] > 0].copy()
    if frame.empty:
        raise ValueError("source export contains no positive target-value captures")
    keys = ["as_of_date", "security_code"]
    if frame.duplicated(keys).any():
        duplicates = frame.loc[frame.duplicated(keys, keep=False), keys].drop_duplicates()
        sample = duplicates.to_dict("records")[:5]
        raise ValueError(f"source export has duplicate signal keys: {sample}")
    frame["target_weight"] = frame["source_target_value"] / float(initial_capital)
    columns = ["as_of_date", "security_code", "target_weight", "source_target_value"]
    return frame[columns].sort_values(keys).reset_index(drop=True)


def write_immutable(frame: pd.DataFrame, output: Path) -> None:
    if output.exists():
        raise FileExistsError(f"refusing to overwrite immutable output: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.writing")
    frame.to_csv(temporary, index=False)
    os.replace(temporary, output)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--initial-capital", type=float, default=1_000_000.0)
    args = parser.parse_args()
    try:
        frame = normalize_export(args.input, initial_capital=args.initial_capital)
        write_immutable(frame, args.output)
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        print(json.dumps({"output": str(args.output), "status": "BLOCK", "error": str(exc)}))
        return 2
    print(json.dumps({"output": str(args.output), "signal_count": len(frame), "status": "PASS"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
