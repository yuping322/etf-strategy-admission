#!/usr/bin/env python3
"""Build an immutable engineering-only historical publication-time bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path

import pandas as pd
import yaml

from etf_strategy_admission.data.bundle import verify_bundle_manifest, write_bundle_manifest

EXPORTER_RELEASE = "build_historical_pit_bundle@20260829"
PUBLICATION_POLICY = "tencent_daily_publication_model_2030/v1"
USE_SCOPE = "engineering_historical_backtest_only"


def build_historical_pit_bundle(source: Path, destination: Path) -> Path:
    source_receipt = verify_bundle_manifest(source)
    if source_receipt["status"] != "PASS":
        raise ValueError(f"source bundle verification failed: {source_receipt}")
    if destination.exists():
        raise FileExistsError(f"refusing to overwrite immutable bundle: {destination}")

    source_manifest_path = source / "bundle_manifest.yaml"
    source_manifest = yaml.safe_load(source_manifest_path.read_text(encoding="utf-8")) or {}
    source_manifest_sha256 = _sha256(source_manifest_path)
    staging = destination.parent / f".staging-{destination.name}-{os.getpid()}"
    if staging.exists():
        raise FileExistsError(f"staging path already exists: {staging}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    try:
        shutil.copytree(source, staging)
        (staging / "bundle_manifest.yaml").unlink()
        market_path = staging / "etf_market_daily.parquet"
        market = pd.read_parquet(market_path)
        market, evidence = _reconstruct_market_known_at(market)
        market.to_parquet(market_path, index=False)

        evidence.update(
            {
                "schema_version": "historical_pit_reconstruction/1.0",
                "use_scope": USE_SCOPE,
                "publication_policy": PUBLICATION_POLICY,
                "source_bundle_id": str(source_manifest.get("bundle_id", "")),
                "source_manifest_sha256": source_manifest_sha256,
                "source_bundle": str(source.resolve()),
            }
        )
        evidence_path = staging / "pit_reconstruction.json"
        evidence_path.write_text(
            json.dumps(evidence, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        evidence_sha256 = _sha256(evidence_path)
        write_bundle_manifest(
            staging,
            source_provider=str(source_manifest.get("source_provider", "")),
            source_version=(
                f"{PUBLICATION_POLICY};parent={source_manifest.get('bundle_id', '')};"
                f"parent_manifest_sha256={source_manifest_sha256};"
                f"evidence_sha256={evidence_sha256}"
            ),
            bundle_id=f"{source_manifest.get('bundle_id', 'etf_bundle')}_engineering_pit_v1",
            exporter_release=EXPORTER_RELEASE,
            exporter_sha256=_sha256(Path(__file__)),
            dataset_schemas=dict(source_manifest.get("dataset_schemas", {})),
            adjustment_policy=str(source_manifest.get("adjustment_policy", "")),
            known_at_policy=(
                f"{PUBLICATION_POLICY}; original operational timestamp in captured_at; "
                f"scope={USE_SCOPE}"
            ),
            pit_policy="modeled publication time; not strict capture evidence or forward input",
            price_basis=source_manifest.get("price_basis"),
        )
        published = verify_bundle_manifest(staging)
        if published["status"] != "PASS":
            raise ValueError(f"reconstructed bundle verification failed: {published}")
        os.replace(staging, destination)
        return destination
    except Exception:
        if staging.exists():
            shutil.rmtree(staging)
        raise


def _parse_operational_known_at(series: pd.Series) -> pd.Series:
    """Parse operational known_at, localizing tz-naive values to Asia/Shanghai before UTC."""
    if isinstance(series.dtype, pd.DatetimeTZDtype):
        return series.dt.tz_convert("UTC").dt.tz_convert("Asia/Shanghai")
    if pd.api.types.is_datetime64_any_dtype(series.dtype):
        return (
            series.dt.tz_localize("Asia/Shanghai")
            .dt.tz_convert("UTC")
            .dt.tz_convert("Asia/Shanghai")
        )
    converted: list[object] = []
    for val in series:
        if pd.isna(val):
            converted.append(pd.NaT)
            continue
        ts = pd.Timestamp(val)
        if ts.tzinfo is None:
            ts = ts.tz_localize("Asia/Shanghai")
        converted.append(ts.tz_convert("UTC"))
    parsed = pd.Series(pd.DatetimeIndex(converted), index=series.index)
    if parsed.dt.tz is None:
        return parsed.dt.tz_localize("Asia/Shanghai")
    return parsed.dt.tz_convert("Asia/Shanghai")


def _reconstruct_market_known_at(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, object]]:
    if "known_at" not in frame.columns:
        raise ValueError("source market data requires explicit operational known_at")
    current = frame.copy()
    captured_at = _parse_operational_known_at(current["known_at"])
    if captured_at.isna().any():
        raise ValueError("source market data contains missing operational known_at")
    trade_date = pd.to_datetime(current["trade_date"], errors="raise")
    if trade_date.dt.tz is None:
        local_trade_date = trade_date.dt.tz_localize("Asia/Shanghai").dt.normalize()
    else:
        local_trade_date = trade_date.dt.tz_convert("Asia/Shanghai").dt.normalize()
    modeled_known_at = local_trade_date + pd.Timedelta(hours=20, minutes=30)
    late_capture = captured_at.dt.normalize().gt(local_trade_date)

    current["captured_at"] = captured_at
    current["known_at"] = modeled_known_at
    current["known_at_source"] = PUBLICATION_POLICY
    current["data_use_scope"] = USE_SCOPE
    late_dates = sorted(local_trade_date.loc[late_capture].dt.date.astype(str).unique().tolist())
    evidence: dict[str, object] = {
        "row_count": int(len(current)),
        "modeled_row_count": int(len(current)),
        "late_operational_capture_row_count": int(late_capture.sum()),
        "late_operational_capture_session_count": len(late_dates),
        "late_operational_capture_sessions": late_dates,
        "trade_date_min": str(local_trade_date.min().date()),
        "trade_date_max": str(local_trade_date.max().date()),
    }
    return current, evidence


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(build_historical_pit_bundle(args.source, args.output))


if __name__ == "__main__":
    main()
