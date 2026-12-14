#!/usr/bin/env python3
"""Incrementally publish one immutable Tencent/Eastmoney daily bundle.

Inputs are a verified immutable predecessor, one XSHG target session and a
credential-free source configuration.  The output is a new immutable bundle
plus an atomically replaced pointer.

``etf_market_daily`` is the only network-fed core-forward dataset: every active
strategy ETF must have the target session or publication fails.  NAV, tracking
indexes, benchmark and regime data are optional Review evidence.  Their source
or publication lag preserves prior rows and is recorded per entity in the
manifest; it never authorizes a strategy that declares the dataset as required.
Invalid predecessor/core data, future rows and manifest mismatches fail closed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pandas as pd
from fetch_tencent_etf_bundle import (
    NAV_SOURCE_VERSION,
    REGIME_RULE_VERSION,
    SYMBOLS,
    TRACKING_INDEXES,
    fetch_daily,
    fetch_nav,
    resolve_target_symbols,
)

from etf_strategy_admission.data.bundle import (
    DATASET_READINESS_POLICY,
    verify_bundle_manifest,
    write_bundle_manifest,
)
from etf_strategy_admission.data.source_adapters import source_catalog
from etf_strategy_admission.data.trading_calendar import sessions

EXPORTER_RELEASE = "update_tencent_etf_bundle@20260904"
KNOWN_AT_POLICY = "operational_capture_preserve_unchanged/v2"
MARKET_VALUE_COLUMNS = ("open", "close", "amount")
DATASET_SCHEMAS = {
    "instrument_master": "instrument_master/2.0",
    "etf_market_daily": "etf_market_daily/2.0",
    "nav_iopv": "nav_iopv/1.0",
    "benchmark_returns": "benchmark_returns/1.0",
    "tracking_benchmark_returns": "tracking_benchmark_returns/1.0",
    "index_market_daily": "index_market_daily/1.0",
    "regime_daily": "regime_daily/1.0",
}
READINESS_SPECS: dict[str, dict[str, Any]] = {
    "etf_market_daily": {
        "role": "core_forward",
        "entity_key": "security_code",
        "required_for": ["intent", "execution", "accounting"],
    },
    "nav_iopv": {
        "role": "optional_review",
        "entity_key": "security_code",
        "required_for": ["premium_discount_review"],
    },
    "tracking_benchmark_returns": {
        "role": "optional_review",
        "entity_key": "security_code",
        "required_for": ["tracking_error_review"],
    },
    "index_market_daily": {
        "role": "optional_review",
        "entity_key": "security_code",
        "required_for": ["index_timing_review"],
    },
    "benchmark_returns": {
        "role": "optional_review",
        "entity_key": "benchmark_id",
        "required_for": ["benchmark_review"],
    },
    "regime_daily": {
        "role": "optional_review",
        "entity_key": None,
        "required_for": ["regime_review"],
    },
}


def _exporter_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def update_bundle(
    previous: Path,
    output_root: Path,
    target_date: str,
    pointer: Path,
    source_config: Path | None = None,
    universe_config: Path | None = None,
    universes: list[str] | None = None,
) -> Path:
    receipt = verify_bundle_manifest(previous)
    if receipt["status"] != "PASS":
        raise ValueError(f"previous bundle verification failed: {receipt}")
    target = pd.Timestamp(target_date).normalize()
    if target not in set(sessions(target, target)):
        _write_pointer(pointer, previous)
        return previous
    old_market = pd.read_parquet(previous / "etf_market_daily.parquet")
    latest = pd.Timestamp(old_market["trade_date"].max()).normalize()
    if target <= latest:
        _write_pointer(pointer, previous)
        return previous

    destination = output_root / f"bundle_date={target.date().isoformat()}"
    if destination.exists():
        existing = verify_bundle_manifest(destination)
        if existing["status"] != "PASS":
            raise ValueError(f"existing daily bundle is invalid: {existing}")
        _write_pointer(pointer, destination)
        return destination

    staging = output_root / f".staging-bundle_date={target.date().isoformat()}-{os.getpid()}"
    if staging.exists():
        raise FileExistsError(f"staging path already exists: {staging}")
    staging.mkdir(parents=True)
    overlap = (latest - pd.Timedelta(days=21)).date().isoformat()
    end = target.date().isoformat()
    endpoints = {
        "tencent_fqkline": "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        "eastmoney_nav": "https://api.fund.eastmoney.com/f10/lsjz",
    }
    if source_config is not None:
        configured = source_catalog(source_config)
        for source_id in endpoints:
            if source_id not in configured:
                raise ValueError(f"source config missing required adapter: {source_id}")
            endpoints[source_id] = str(configured[source_id]["endpoint"])
    # Keep the PIT column compatible with the immutable bundle schema.  Older
    # bundles use an Asia/Shanghai tz-aware timestamp; assigning an ISO string
    # creates an object column and makes PyArrow reject the mixed datetime/string
    # frame during the first incremental publish.
    known_at = pd.Timestamp.now(tz="Asia/Shanghai")
    old_market = _ensure_operational_known_at(old_market, known_at)
    try:
        market_updates: list[pd.DataFrame] = []
        nav_updates: list[pd.DataFrame] = []
        nav_errors: dict[str, str] = {}
        target_symbols = (
            dict(SYMBOLS)
            if universe_config is None
            else resolve_target_symbols(universe_config=universe_config, universes=universes)[0]
        )
        for security_code, (symbol, _, _) in target_symbols.items():
            frame = fetch_daily(symbol, overlap, end, endpoint=endpoints["tencent_fqkline"])
            frame.insert(1, "security_code", security_code)
            frame["known_at"] = known_at
            market_updates.append(frame)
            try:
                nav_updates.append(
                    fetch_nav(security_code, overlap, end, endpoint=endpoints["eastmoney_nav"])
                )
            except Exception as exc:
                nav_errors[security_code] = _exception_summary(exc)
        market = _merge_market_rows_preserving_known_at(
            old_market,
            _normalize_known_at(pd.concat(market_updates, ignore_index=True)),
        )
        market_missing = _missing_target_entities(
            market,
            target,
            entity_key="security_code",
            expected_entities=sorted(target_symbols),
        )
        if market_missing:
            raise RuntimeError(
                "Tencent market data is not updated to target session for: "
                + ",".join(market_missing)
            )
        nav = _merge_optional_updates(
            pd.read_parquet(previous / "nav_iopv.parquet"),
            nav_updates,
            ["trade_date", "security_code"],
        )

        index_updates: list[pd.DataFrame] = []
        tracking_updates: list[pd.DataFrame] = []
        tracking_errors: dict[str, str] = {}
        csi300: pd.DataFrame | None = None
        for security_code, (symbol, index_code, index_id) in TRACKING_INDEXES.items():
            try:
                index = fetch_daily(
                    symbol,
                    overlap,
                    end,
                    include_ohlc=True,
                    endpoint=endpoints["tencent_fqkline"],
                )
            except Exception as exc:
                tracking_errors[security_code] = _exception_summary(exc)
                continue
            ordered = index.sort_values("trade_date").copy()
            ordered["benchmark_return"] = ordered["close"].pct_change(fill_method=None)
            tracking_updates.append(
                pd.DataFrame(
                    {
                        "trade_date": ordered["trade_date"],
                        "security_code": security_code,
                        "benchmark_id": index_code,
                        "benchmark_return": ordered["benchmark_return"],
                        "benchmark_source": f"tencent_fqkline:{symbol}",
                        "tracking_index_id": index_id,
                    }
                ).iloc[1:]
            )
            if symbol == "sh000300":
                csi300 = ordered
                index_updates.append(
                    ordered[["trade_date", "high", "low", "close"]].assign(
                        security_code="000300.XSHG"
                    )
                )
        index_daily = _merge_optional_updates(
            pd.read_parquet(previous / "index_market_daily.parquet"),
            index_updates,
            ["trade_date", "security_code"],
        )
        tracking = _merge_optional_updates(
            pd.read_parquet(previous / "tracking_benchmark_returns.parquet"),
            tracking_updates,
            ["trade_date", "security_code"],
        )
        benchmark_updates: list[pd.DataFrame] = []
        if csi300 is not None:
            benchmark_update = csi300[["trade_date", "close"]].copy()
            benchmark_update["benchmark_return"] = benchmark_update["close"].pct_change(
                fill_method=None
            )
            benchmark_update["benchmark_id"] = "etf_composite_benchmark_v1"
            benchmark_updates.append(
                benchmark_update.iloc[1:][
                    ["trade_date", "benchmark_id", "benchmark_return"]
                ]
            )
        benchmark = _merge_optional_updates(
            pd.read_parquet(previous / "benchmark_returns.parquet"),
            benchmark_updates,
            ["trade_date", "benchmark_id"],
        )
        csi_close = index_daily.loc[
            index_daily["security_code"].eq("000300.XSHG"), ["trade_date", "close"]
        ].sort_values("trade_date")
        csi_close["sma_200"] = csi_close["close"].rolling(200, min_periods=200).mean()
        csi_close["regime_id"] = csi_close.apply(
            lambda row: (
                "warmup"
                if pd.isna(row["sma_200"])
                else ("risk_on" if float(row["close"]) >= float(row["sma_200"]) else "risk_off")
            ),
            axis=1,
        )
        regime = csi_close[["trade_date", "regime_id"]]

        csi300_error = tracking_errors.get("510300.SH")
        readiness = _build_dataset_readiness(
            target=target,
            captured_at=known_at,
            datasets={
                "etf_market_daily": market,
                "nav_iopv": nav,
                "tracking_benchmark_returns": tracking,
                "index_market_daily": index_daily,
                "benchmark_returns": benchmark,
                "regime_daily": regime,
            },
            expected_entities={
                "etf_market_daily": sorted(target_symbols),
                "nav_iopv": sorted(target_symbols),
                "tracking_benchmark_returns": sorted(TRACKING_INDEXES),
                "index_market_daily": ["000300.XSHG"],
                "benchmark_returns": ["etf_composite_benchmark_v1"],
                "regime_daily": ["market_regime"],
            },
            fetch_errors={
                "nav_iopv": nav_errors,
                "tracking_benchmark_returns": tracking_errors,
                "index_market_daily": (
                    {"000300.XSHG": csi300_error} if csi300_error is not None else {}
                ),
                "benchmark_returns": (
                    {"etf_composite_benchmark_v1": csi300_error}
                    if csi300_error is not None
                    else {}
                ),
                "regime_daily": (
                    {"market_regime": csi300_error} if csi300_error is not None else {}
                ),
            },
        )

        shutil.copy2(previous / "instrument_master.parquet", staging / "instrument_master.parquet")
        market.to_parquet(staging / "etf_market_daily.parquet", index=False)
        nav.to_parquet(staging / "nav_iopv.parquet", index=False)
        benchmark.to_parquet(staging / "benchmark_returns.parquet", index=False)
        tracking.to_parquet(staging / "tracking_benchmark_returns.parquet", index=False)
        index_daily.to_parquet(staging / "index_market_daily.parquet", index=False)
        regime.to_parquet(staging / "regime_daily.parquet", index=False)
        write_bundle_manifest(
            staging,
            source_provider="tencent_fqkline+eastmoney_nav",
            source_version=(
                f"{target.date().isoformat()}/qfq-day+{REGIME_RULE_VERSION}+"
                f"{NAV_SOURCE_VERSION}+tracking-index-v1+index-csi300-ohlc-v1"
            ),
            bundle_id=f"etf_daily_tencent_{target.date().isoformat()}",
            exporter_release=EXPORTER_RELEASE,
            exporter_sha256=_exporter_sha256(),
            dataset_schemas=DATASET_SCHEMAS,
            adjustment_policy="Tencent qfq OHLC; Eastmoney published unit NAV",
            known_at_policy=KNOWN_AT_POLICY,
            pit_policy="no rows after target session",
            dataset_readiness=readiness,
        )
        published = verify_bundle_manifest(staging)
        if published["status"] != "PASS":
            raise ValueError(f"published bundle verification failed: {published}")
        os.replace(staging, destination)
        _write_pointer(pointer, destination)
        print(json.dumps({"dataset_readiness": readiness}, ensure_ascii=False, sort_keys=True))
        return destination
    except Exception:
        if staging.exists():
            shutil.rmtree(staging)
        raise


def _replace_rows(old: pd.DataFrame, new: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    combined = pd.concat([old, new], ignore_index=True)
    combined["trade_date"] = pd.to_datetime(combined["trade_date"])
    return combined.drop_duplicates(keys, keep="last").sort_values(keys).reset_index(drop=True)


def _merge_optional_updates(
    old: pd.DataFrame,
    updates: list[pd.DataFrame],
    keys: list[str],
) -> pd.DataFrame:
    """Retain the immutable predecessor when an optional source yields no rows."""
    nonempty = [frame for frame in updates if not frame.empty]
    if not nonempty:
        return old.copy()
    return _replace_rows(old, pd.concat(nonempty, ignore_index=True), keys)


def _build_dataset_readiness(
    *,
    target: pd.Timestamp,
    captured_at: pd.Timestamp,
    datasets: dict[str, pd.DataFrame],
    expected_entities: dict[str, list[str]],
    fetch_errors: dict[str, dict[str, str]],
) -> dict[str, Any]:
    target_text = target.date().isoformat()
    evidence: dict[str, Any] = {}
    for logical_name, frame in datasets.items():
        spec = READINESS_SPECS[logical_name]
        entities = expected_entities[logical_name]
        latest = _latest_dates_by_entity(frame, spec["entity_key"], entities)
        missing = sorted(entity for entity, value in latest.items() if value != target_text)
        errors = dict(sorted(fetch_errors.get(logical_name, {}).items()))
        evidence[logical_name] = {
            "role": spec["role"],
            "required_for": spec["required_for"],
            "entity_key": spec["entity_key"],
            "expected_entities": entities,
            "latest_date_by_entity": latest,
            "missing_entities": missing,
            "fetch_errors": errors,
            "status": "READY" if not missing and not errors else "LATE",
        }
    return {
        "policy_version": DATASET_READINESS_POLICY,
        "target_session": target_text,
        "captured_at": captured_at.isoformat(),
        "datasets": evidence,
    }


def _missing_target_entities(
    frame: pd.DataFrame,
    target: pd.Timestamp,
    *,
    entity_key: str | None,
    expected_entities: list[str],
) -> list[str]:
    latest = _latest_dates_by_entity(frame, entity_key, expected_entities)
    target_text = target.date().isoformat()
    return sorted(entity for entity, value in latest.items() if value != target_text)


def _latest_dates_by_entity(
    frame: pd.DataFrame,
    entity_key: str | None,
    expected_entities: list[str],
) -> dict[str, str | None]:
    dates = pd.to_datetime(frame["trade_date"], errors="coerce")
    if dates.isna().any():
        raise ValueError("dataset contains invalid trade_date")
    if entity_key is None:
        latest = dates.max()
        value = None if pd.isna(latest) else pd.Timestamp(latest).date().isoformat()
        return {entity: value for entity in expected_entities}
    if entity_key not in frame.columns:
        raise ValueError(f"dataset missing readiness entity key: {entity_key}")
    entity_values = frame[entity_key].astype(str)
    result: dict[str, str | None] = {}
    for entity in expected_entities:
        latest = dates.loc[entity_values.eq(entity)].max()
        result[entity] = None if pd.isna(latest) else pd.Timestamp(latest).date().isoformat()
    return result


def _exception_summary(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:500]


def _merge_market_rows_preserving_known_at(
    old: pd.DataFrame,
    new: pd.DataFrame,
) -> pd.DataFrame:
    """Keep the first capture timestamp unless provider values actually changed."""
    keys = ["trade_date", "security_code"]
    required = {*keys, *MARKET_VALUE_COLUMNS, "known_at"}
    for label, frame in (("old", old), ("new", new)):
        missing = sorted(required - set(frame.columns))
        if missing:
            raise ValueError(f"{label} market frame missing columns: {missing}")
        if frame.duplicated(keys).any():
            raise ValueError(f"{label} market frame contains duplicate keys")
        if frame["known_at"].isna().any():
            raise ValueError(f"{label} market frame contains missing known_at")

    old_lookup = old.set_index(keys)
    updates = new.copy()
    update_index = pd.MultiIndex.from_frame(updates[keys])
    matched = update_index.isin(old_lookup.index)
    if matched.any():
        matched_index = update_index[matched]
        previous = old_lookup.loc[matched_index]
        current = updates.loc[matched, list(MARKET_VALUE_COLUMNS)].reset_index(drop=True)
        previous_values = previous.loc[:, list(MARKET_VALUE_COLUMNS)].reset_index(drop=True)
        unchanged = pd.Series(True, index=current.index)
        for column in MARKET_VALUE_COLUMNS:
            unchanged &= current[column].eq(previous_values[column]) | (
                current[column].isna() & previous_values[column].isna()
            )
        matched_positions = updates.index[matched]
        unchanged_positions = matched_positions[unchanged.to_numpy()]
        previous_known_at = previous.loc[unchanged.to_numpy(), "known_at"].to_numpy()
        updates.loc[unchanged_positions, "known_at"] = previous_known_at
    return _replace_rows(old, updates, keys)


def _normalize_known_at(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize PIT timestamps to one explicit Asia/Shanghai dtype."""
    if "known_at" not in frame.columns:
        return frame
    normalized = frame.copy()
    parsed = pd.to_datetime(normalized["known_at"], errors="raise", utc=True)
    normalized["known_at"] = parsed.dt.tz_convert("Asia/Shanghai").dt.as_unit("us")
    return normalized


def _ensure_operational_known_at(
    frame: pd.DataFrame,
    captured_at: pd.Timestamp,
) -> pd.DataFrame:
    """Assign honest current capture time to timestamps missing from legacy bundles."""
    current = frame.copy()
    if "known_at" not in current.columns:
        current["known_at"] = captured_at
        return _normalize_known_at(current)
    current = _normalize_known_at(current)
    current["known_at"] = current["known_at"].fillna(captured_at)
    return current


def _write_pointer(pointer: Path, bundle: Path) -> None:
    pointer.parent.mkdir(parents=True, exist_ok=True)
    temporary = pointer.with_name(f".{pointer.name}.writing")
    temporary.write_text(str(bundle.resolve()) + "\n", encoding="utf-8")
    os.replace(temporary, pointer)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--target-date", required=True)
    parser.add_argument("--pointer", type=Path, required=True)
    parser.add_argument("--source-config", type=Path, default=None)
    parser.add_argument("--universe-config", type=Path, default=None)
    parser.add_argument("--universes", nargs="+", default=None)
    args = parser.parse_args()
    print(
        update_bundle(
            args.previous,
            args.output_root,
            args.target_date,
            args.pointer,
            args.source_config,
            universe_config=args.universe_config,
            universes=args.universes,
        )
    )


if __name__ == "__main__":
    main()
