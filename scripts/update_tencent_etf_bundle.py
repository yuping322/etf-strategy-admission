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
import inspect
import json
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd
from fetch_tencent_etf_bundle import (
    DEFAULT_EASTMONEY_KLINE_ENDPOINT,
    NAV_SOURCE_VERSION,
    REGIME_RULE_VERSION,
    SYMBOLS,
    TRACKING_INDEXES,
    _canonical_index_code,
    _short_index_code,
    fetch_daily,
    fetch_nav,
    resolve_target_catalog,
    selected_nav_codes,
)

from etf_strategy_admission.data.bundle import (
    DATASET_READINESS_POLICY,
    verify_bundle_manifest,
    write_bundle_manifest,
)
from etf_strategy_admission.data.fetchers import (
    EastmoneyKlineFetcher,
    FailoverMarketDataFetcher,
    TencentFqklineFetcher,
    align_corporate_actions_ex_dates,
    check_unexplained_adj_factor_jumps,
    fetch_corporate_actions,
    fetch_dual_basis_daily,
    resolve_universe_symbols,
    to_tencent_symbol,
)
from etf_strategy_admission.data.fetchers.failover import (
    resolve_corporate_actions_per_symbol,
)
from etf_strategy_admission.data.source_adapters import source_catalog
from etf_strategy_admission.data.trading_calendar import sessions

_DEFAULT_FETCH_DAILY = fetch_daily
EXPORTER_RELEASE = "update_tencent_etf_bundle@20261214"
KNOWN_AT_POLICY = "operational_capture_preserve_unchanged/v2"
MARKET_VALUE_COLUMNS = ("open", "close", "amount")
CARRY_FORWARD_OPTIONAL_TABLES = (
    "macro_bond_yield",
    "index_valuation",
    "macro_fx_usdcny",
    "etf_share_flow",
    "etf_nav_premium",
    "etf_option_iv_surface",
    "underlying_calendar",
    "cross_border_calendar",
    "industry_membership",
)
DATASET_SCHEMAS = {
    "instrument_master": "instrument_master/2.0",
    "etf_market_daily": "etf_market_daily/2.0",
    "nav_iopv": "nav_iopv/1.0",
    "benchmark_returns": "benchmark_returns/1.0",
    "tracking_benchmark_returns": "tracking_benchmark_returns/1.0",
    "index_market_daily": "index_market_daily/1.0",
    "regime_daily": "regime_daily/1.0",
    "corporate_actions": "corporate_actions/1.0",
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


def _detect_price_basis(
    receipt: dict[str, Any],
    old_market: pd.DataFrame,
    explicit_basis: str | None,
) -> str:
    from_manifest = str(receipt.get("price_basis", "") or "").strip()
    inferred = (
        from_manifest
        if from_manifest in {"raw_with_adj_factor", "qfq_legacy"}
        else ("raw_with_adj_factor" if "adj_factor" in old_market.columns else "qfq_legacy")
    )
    if explicit_basis:
        if explicit_basis not in {"raw_with_adj_factor", "qfq_legacy"}:
            raise ValueError(f"unsupported price_basis: {explicit_basis}")
        if explicit_basis != inferred:
            raise ValueError(
                f"cannot mix price_basis in incremental update: predecessor is {inferred}, "
                f"requested {explicit_basis}; build a fresh bundle instead"
            )
        return explicit_basis
    return inferred


INTRADAY_CUTOFF_HOUR = 15
INTRADAY_CUTOFF_MINUTE = 5


def _assert_post_close_cutoff(
    target: pd.Timestamp,
    *,
    now: pd.Timestamp,
    allow_intraday: bool,
) -> None:
    """Block publishing an official daily bundle before 15:05 Asia/Shanghai on target session."""
    if allow_intraday:
        return
    now_cst = (
        now.tz_localize("Asia/Shanghai")
        if now.tzinfo is None
        else now.tz_convert("Asia/Shanghai")
    )
    cutoff_cst = pd.Timestamp(target.date(), tz="Asia/Shanghai") + pd.Timedelta(
        INTRADAY_CUTOFF_HOUR * 60 + INTRADAY_CUTOFF_MINUTE, unit="min"
    )
    if now_cst < cutoff_cst:
        raise RuntimeError(
            f"Refusing to publish official daily bundle for {target.date().isoformat()} "
            f"before {cutoff_cst.isoformat()} (current Asia/Shanghai time: {now_cst.isoformat()}); "
            "pass --allow-intraday to override"
        )


def update_bundle(
    previous: Path,
    output_root: Path,
    target_date: str,
    pointer: Path,
    source_config: Path | None = None,
    universe_config: Path | None = None,
    universes: list[str] | None = None,
    catalog_config: Path | None = None,
    price_basis: str | None = None,
    failover_fetcher: FailoverMarketDataFetcher | None = None,
    backfill_start: str | None = None,
    corporate_actions_fetcher: Callable[[str, str, str], pd.DataFrame] | None = None,
    allow_intraday: bool = False,
    now: pd.Timestamp | None = None,
) -> Path:
    receipt = verify_bundle_manifest(previous)
    if receipt["status"] != "PASS":
        raise ValueError(f"previous bundle verification failed: {receipt}")
    target = pd.Timestamp(target_date).normalize()
    if target not in set(sessions(target, target)):
        _write_pointer_no_regress(pointer, previous)
        return previous
    old_market = pd.read_parquet(previous / "etf_market_daily.parquet")
    latest = pd.Timestamp(old_market["trade_date"].max()).normalize()
    if target <= latest:
        _write_pointer_no_regress(pointer, previous)
        return previous

    now_cst = (
        pd.Timestamp.now(tz="Asia/Shanghai")
        if now is None
        else (
            now.tz_localize("Asia/Shanghai")
            if now.tzinfo is None
            else now.tz_convert("Asia/Shanghai")
        )
    )
    _assert_post_close_cutoff(target, now=now_cst, allow_intraday=allow_intraday)

    resolved_basis = _detect_price_basis(receipt, old_market, price_basis)
    destination = output_root / f"bundle_date={target.date().isoformat()}"
    if destination.exists():
        existing = verify_bundle_manifest(destination)
        if existing["status"] != "PASS":
            raise ValueError(f"existing daily bundle is invalid: {existing}")
        _write_pointer_no_regress(pointer, destination)
        return destination

    staging = output_root / f".staging-bundle_date={target.date().isoformat()}-{os.getpid()}"
    if staging.exists():
        raise FileExistsError(f"staging path already exists: {staging}")
    staging.mkdir(parents=True)
    overlap = (latest - pd.Timedelta(21, unit="D")).date().isoformat()
    end = target.date().isoformat()
    endpoints = {
        "tencent_fqkline": "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        "eastmoney_nav": "https://api.fund.eastmoney.com/f10/lsjz",
    }
    eastmoney_kline_endpoint = DEFAULT_EASTMONEY_KLINE_ENDPOINT
    if source_config is not None:
        configured = source_catalog(source_config)
        for source_id in endpoints:
            if source_id not in configured:
                raise ValueError(f"source config missing required adapter: {source_id}")
            endpoints[source_id] = str(configured[source_id]["endpoint"])
        if "eastmoney_kline" in configured:
            eastmoney_kline_endpoint = str(configured["eastmoney_kline"]["endpoint"])

    # Use FailoverMarketDataFetcher in production; retain compatibility when legacy
    # unit tests monkeypatch module-level fetch_daily directly.
    use_failover = failover_fetcher is not None or fetch_daily is _DEFAULT_FETCH_DAILY
    if failover_fetcher is not None:
        failover = failover_fetcher
    else:
        failover = FailoverMarketDataFetcher(
            [
                TencentFqklineFetcher(endpoint=endpoints["tencent_fqkline"]),
                EastmoneyKlineFetcher(endpoint=eastmoney_kline_endpoint),
            ]
        )

    known_at = now_cst
    # Catch-up publishing after the next session has opened: stamp known_at at the
    # target post-close cutoff so daily-paper decision timing remains valid.
    next_sessions = sessions(
        target + pd.Timedelta(1, unit="D"),
        target + pd.Timedelta(15, unit="D"),
    )
    if len(next_sessions):
        next_open = pd.Timestamp(next_sessions[0].date(), tz="Asia/Shanghai") + pd.Timedelta(
            9 * 60 + 30, unit="min"
        )
        if now_cst >= next_open:
            known_at = pd.Timestamp(target.date(), tz="Asia/Shanghai") + pd.Timedelta(
                15 * 60 + 5, unit="min"
            )
    old_market = _ensure_operational_known_at(old_market, known_at)
    try:
        market_updates: list[pd.DataFrame] = []
        nav_updates: list[pd.DataFrame] = []
        nav_errors: dict[str, str] = {}
        fetch_audit: dict[str, dict[str, object]] = {}

        if universe_config is not None:
            catalog_entries, target_symbols, tracking_indexes, _, _ = resolve_target_catalog(
                universe_config=universe_config,
                universes=universes,
                catalog_config=catalog_config,
            )
            signal_only_codes = resolve_universe_symbols(
                universe_config, universes
            ).signal_only_codes
        else:
            catalog_entries = {code: None for code in SYMBOLS}
            target_symbols = dict(SYMBOLS)
            tracking_indexes = dict(TRACKING_INDEXES)
            signal_only_codes = ()

        old_inst_path = previous / "instrument_master.parquet"
        existing_codes = (
            set(pd.read_parquet(old_inst_path)["security_code"].astype(str))
            if old_inst_path.exists()
            else set(old_market["security_code"].astype(str))
        )
        default_backfill = (
            backfill_start
            or pd.Timestamp(pd.to_datetime(old_market["trade_date"]).min()).date().isoformat()
        )
        nav_codes = selected_nav_codes(universe_config)
        fetch_start_by_code: dict[str, str] = {}
        for security_code, (symbol, _, _) in target_symbols.items():
            prev_rows = old_market.loc[old_market["security_code"].eq(security_code)].copy()
            fetch_start = overlap if security_code in existing_codes else default_backfill
            fetch_start_by_code[security_code] = fetch_start
            prev_close: float | None = None
            if not prev_rows.empty:
                prev_rows["trade_date"] = pd.to_datetime(prev_rows["trade_date"])
                prior = prev_rows.loc[
                    prev_rows["trade_date"].lt(pd.Timestamp(fetch_start))
                ].sort_values("trade_date")
                if not prior.empty:
                    last_row = prior.iloc[-1]
                    raw_c = float(last_row["close"])
                    if resolved_basis == "raw_with_adj_factor" and "adj_factor" in prior.columns:
                        raw_f = float(last_row["adj_factor"])
                        if raw_f > 0:
                            prev_close = raw_c * raw_f
                    else:
                        prev_close = raw_c
            if use_failover:
                if resolved_basis == "raw_with_adj_factor":
                    fetched = fetch_dual_basis_daily(
                        failover,
                        security_code,
                        fetch_start,
                        end,
                        prev_close=prev_close,
                        include_ohlc={"high", "low"}.issubset(old_market.columns),
                        prev_frame=prev_rows if not prev_rows.empty else None,
                    )
                else:
                    fetched = failover.fetch_daily(
                        security_code,
                        fetch_start,
                        end,
                        prev_close=prev_close,
                        adjust="qfq",
                    )
                frame = fetched.frame.copy()
                fetch_audit[security_code] = {
                    "source_id": fetched.source_id,
                    "failover_used": fetched.failover_used,
                    "retries": fetched.retries,
                    "warnings": list(fetched.warnings),
                }
            else:
                frame = fetch_daily(symbol, fetch_start, end, endpoint=endpoints["tencent_fqkline"])
                fetch_audit[security_code] = {
                    "source_id": "tencent_fqkline",
                    "failover_used": False,
                    "retries": 0,
                    "warnings": [],
                }
            frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.normalize()
            frame = (
                frame.drop_duplicates(subset=["trade_date"], keep="last")
                .sort_values("trade_date")
                .reset_index(drop=True)
            )
            frame.insert(1, "security_code", security_code)
            frame["known_at"] = known_at
            market_updates.append(frame)
            if nav_codes is not None and security_code not in nav_codes:
                continue
            try:
                nav_updates.append(
                    fetch_nav(security_code, fetch_start, end, endpoint=endpoints["eastmoney_nav"])
                )
            except Exception as exc:
                nav_errors[security_code] = _exception_summary(exc)

        failover_codes = {
            code for code, meta in fetch_audit.items() if bool(meta.get("failover_used"))
        }
        market = _merge_market_rows_preserving_known_at(
            old_market,
            _normalize_known_at(pd.concat(market_updates, ignore_index=True)),
            failover_codes=failover_codes,
        )
        market_missing = _missing_target_entities(
            market,
            target,
            entity_key="security_code",
            expected_entities=sorted(target_symbols),
        )
        if market_missing:
            raise RuntimeError(
                "Market data is not updated to target session for: "
                + ",".join(market_missing)
            )
        prev_nav_path = previous / "nav_iopv.parquet"
        prev_nav = (
            pd.read_parquet(prev_nav_path)
            if prev_nav_path.is_file()
            else pd.DataFrame(columns=["trade_date", "security_code", "nav", "iopv", "nav_source"])
        )
        nav = _merge_optional_updates(
            prev_nav,
            nav_updates,
            ["trade_date", "security_code"],
        )

        index_updates: list[pd.DataFrame] = []
        tracking_updates: list[pd.DataFrame] = []
        tracking_errors: dict[str, str] = {}
        index_errors: dict[str, str] = {}
        csi300: pd.DataFrame | None = None
        for security_code, (symbol, index_code, index_id) in tracking_indexes.items():
            try:
                if use_failover:
                    idx_res = failover.fetch_daily(
                        index_code, overlap, end, include_ohlc=True, adjust="none"
                    )
                    index = idx_res.frame
                    idx_source = f"{idx_res.source_id}:{symbol}"
                else:
                    index = fetch_daily(
                        symbol,
                        overlap,
                        end,
                        include_ohlc=True,
                        endpoint=endpoints["tencent_fqkline"],
                    )
                    idx_source = f"tencent_fqkline:{symbol}"
            except Exception as exc:
                tracking_errors[security_code] = _exception_summary(exc)
                continue
            ordered = index.copy()
            ordered["trade_date"] = pd.to_datetime(ordered["trade_date"]).dt.normalize()
            ordered = (
                ordered.drop_duplicates(subset=["trade_date"], keep="last")
                .sort_values("trade_date")
                .reset_index(drop=True)
            )
            ordered["benchmark_return"] = ordered["close"].pct_change(fill_method=None)
            tracking_updates.append(
                pd.DataFrame(
                    {
                        "trade_date": ordered["trade_date"],
                        "security_code": security_code,
                        "benchmark_id": index_code,
                        "benchmark_return": ordered["benchmark_return"],
                        "benchmark_source": idx_source,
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
        csi300_error: str | None = tracking_errors.get("510300.SH")
        if csi300 is None and "510300.SH" not in tracking_indexes:
            try:
                if use_failover:
                    idx_res = failover.fetch_daily(
                        "000300.SH", overlap, end, include_ohlc=True, adjust="none"
                    )
                    csi300 = idx_res.frame.sort_values("trade_date").copy()
                else:
                    csi300 = (
                        fetch_daily(
                            "sh000300",
                            overlap,
                            end,
                            include_ohlc=True,
                            endpoint=endpoints["tencent_fqkline"],
                        )
                        .sort_values("trade_date")
                        .copy()
                    )
                index_updates.append(
                    csi300[["trade_date", "high", "low", "close"]].assign(
                        security_code="000300.XSHG"
                    )
                )
            except Exception as exc:
                csi300_error = _exception_summary(exc)

        prev_index_path = previous / "index_market_daily.parquet"
        prev_index = (
            pd.read_parquet(prev_index_path)
            if prev_index_path.is_file()
            else pd.DataFrame(columns=["trade_date", "high", "low", "close", "security_code"])
        )
        existing_index_codes = (
            set(prev_index["security_code"].astype(str))
            if not prev_index.empty and "security_code" in prev_index.columns
            else set()
        )
        extra_index_targets: dict[str, str] = {}
        for entry in catalog_entries.values():
            if entry is not None and entry.tracking_index is not None:
                if entry.tracking_index.include_in_index_market_daily:
                    canonical = entry.tracking_index.index_market_code or _canonical_index_code(
                        entry.tracking_index.code
                    )
                    if canonical != "000300.XSHG":
                        extra_index_targets[canonical] = _short_index_code(
                            entry.tracking_index.code
                        )
        for sig_code in signal_only_codes:
            canonical = _canonical_index_code(sig_code)
            if canonical != "000300.XSHG":
                extra_index_targets[canonical] = _short_index_code(sig_code)
        for canonical_code, fetch_code in sorted(extra_index_targets.items()):
            idx_start = overlap if canonical_code in existing_index_codes else default_backfill
            try:
                if use_failover:
                    extra_res = failover.fetch_daily(
                        fetch_code, idx_start, end, include_ohlc=True, adjust="none"
                    )
                    extra_df = extra_res.frame.sort_values("trade_date").copy()
                else:
                    extra_df = (
                        fetch_daily(
                            to_tencent_symbol(fetch_code),
                            idx_start,
                            end,
                            include_ohlc=True,
                            endpoint=endpoints["tencent_fqkline"],
                        )
                        .sort_values("trade_date")
                        .copy()
                    )
                index_updates.append(
                    extra_df[["trade_date", "high", "low", "close"]].assign(
                        security_code=canonical_code
                    )
                )
            except Exception as exc:
                index_errors[canonical_code] = _exception_summary(exc)

        index_daily = _merge_optional_updates(
            prev_index,
            index_updates,
            ["trade_date", "security_code"],
        )
        prev_tracking_path = previous / "tracking_benchmark_returns.parquet"
        prev_tracking = (
            pd.read_parquet(prev_tracking_path)
            if prev_tracking_path.is_file()
            else pd.DataFrame(
                columns=[
                    "trade_date",
                    "security_code",
                    "benchmark_id",
                    "benchmark_return",
                    "benchmark_source",
                    "tracking_index_id",
                ]
            )
        )
        tracking = _merge_optional_updates(
            prev_tracking,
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
        prev_bench_path = previous / "benchmark_returns.parquet"
        prev_bench = (
            pd.read_parquet(prev_bench_path)
            if prev_bench_path.is_file()
            else pd.DataFrame(columns=["trade_date", "benchmark_id", "benchmark_return"])
        )
        benchmark = _merge_optional_updates(
            prev_bench,
            benchmark_updates,
            ["trade_date", "benchmark_id"],
        )
        csi_close = (
            index_daily.loc[
                index_daily["security_code"].eq("000300.XSHG"), ["trade_date", "close"]
            ]
            .drop_duplicates(subset=["trade_date"], keep="last")
            .sort_values("trade_date")
            .reset_index(drop=True)
        )
        if csi_close.empty:
            regime = pd.DataFrame(columns=["trade_date", "regime_id"])
        else:
            csi_close["sma_200"] = csi_close["close"].rolling(200, min_periods=200).mean()
            csi_close["regime_id"] = csi_close.apply(
                lambda row: (
                    "warmup"
                    if pd.isna(row["sma_200"])
                    else (
                        "risk_on"
                        if float(row["close"]) >= float(row["sma_200"])
                        else "risk_off"
                    )
                ),
                axis=1,
            )
            regime = csi_close[["trade_date", "regime_id"]]

        expected_index_entities = sorted({"000300.XSHG", *extra_index_targets.keys()})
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
                "tracking_benchmark_returns": sorted(tracking_indexes),
                "index_market_daily": expected_index_entities,
                "benchmark_returns": ["etf_composite_benchmark_v1"],
                "regime_daily": ["market_regime"],
            },
            fetch_errors={
                "nav_iopv": nav_errors,
                "tracking_benchmark_returns": tracking_errors,
                "index_market_daily": {
                    **index_errors,
                    **({"000300.XSHG": csi300_error} if csi300_error is not None else {}),
                },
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
        readiness["fetch_audit"] = fetch_audit
        if isinstance(readiness.get("datasets"), dict) and isinstance(
            readiness["datasets"].get("etf_market_daily"), dict
        ):
            readiness["datasets"]["etf_market_daily"]["source_by_entity"] = fetch_audit
        # Keep instrument_master synchronized when catalog adds new symbols or settlement_cycle.
        old_instruments = pd.read_parquet(previous / "instrument_master.parquet")
        updated_instruments = _sync_instrument_master(
            old_instruments, target_symbols, catalog_entries, market
        )
        updated_instruments.to_parquet(staging / "instrument_master.parquet", index=False)
        market.to_parquet(staging / "etf_market_daily.parquet", index=False)
        nav.to_parquet(staging / "nav_iopv.parquet", index=False)
        benchmark.to_parquet(staging / "benchmark_returns.parquet", index=False)
        tracking.to_parquet(staging / "tracking_benchmark_returns.parquet", index=False)
        index_daily.to_parquet(staging / "index_market_daily.parquet", index=False)
        regime.to_parquet(staging / "regime_daily.parquet", index=False)

        active_schemas = dict(DATASET_SCHEMAS)
        if resolved_basis == "raw_with_adj_factor":
            ca_errors: dict[str, str] = {}
            ca_df = _build_corporate_actions_frame(
                market=market,
                previous_dir=previous,
                target_codes=sorted(target_symbols),
                start=overlap,
                end=target.date().isoformat(),
                start_by_code=fetch_start_by_code,
                corporate_actions_fetcher=(
                    corporate_actions_fetcher
                    if corporate_actions_fetcher is not None
                    else (fetch_corporate_actions if failover_fetcher is None else None)
                ),
                errors_out=ca_errors,
                known_at=known_at,
            )
            ca_df.to_parquet(staging / "corporate_actions.parquet", index=False)
            if ca_errors:
                readiness["corporate_action_errors"] = dict(sorted(ca_errors.items()))
            ca_warnings = check_unexplained_adj_factor_jumps(market, ca_df)
            if ca_warnings:
                readiness["corporate_action_warnings"] = ca_warnings
        else:
            active_schemas.pop("corporate_actions", None)

        for opt_name in CARRY_FORWARD_OPTIONAL_TABLES:
            dst_file = staging / f"{opt_name}.parquet"
            dst_dir = staging / opt_name
            if dst_file.exists() or dst_dir.exists():
                continue
            src_file = previous / f"{opt_name}.parquet"
            src_dir = previous / opt_name
            if src_file.is_file():
                shutil.copy2(src_file, dst_file)
            elif src_dir.is_dir():
                shutil.copytree(src_dir, dst_dir)

        write_bundle_manifest(
            staging,
            source_provider=(
                "tencent_fqkline+eastmoney_kline+eastmoney_nav"
                if any(bool(m.get("failover_used")) for m in fetch_audit.values())
                else "tencent_fqkline+eastmoney_nav"
            ),
            source_version=(
                f"{target.date().isoformat()}/{resolved_basis}+{REGIME_RULE_VERSION}+"
                f"{NAV_SOURCE_VERSION}+tracking-index-v1+index-csi300-ohlc-v1"
            ),
            bundle_id=f"etf_daily_tencent_{target.date().isoformat()}",
            exporter_release=EXPORTER_RELEASE,
            exporter_sha256=_exporter_sha256(),
            dataset_schemas=active_schemas,
            adjustment_policy=(
                "Raw OHLCV + adj_factor + corporate_actions; Eastmoney published unit NAV"
                if resolved_basis == "raw_with_adj_factor"
                else "Tencent qfq OHLC; Eastmoney published unit NAV"
            ),
            known_at_policy=KNOWN_AT_POLICY,
            pit_policy="no rows after target session",
            dataset_readiness=readiness,
            price_basis=resolved_basis,
        )
        published = verify_bundle_manifest(staging)
        if published["status"] != "PASS":
            raise ValueError(f"published bundle verification failed: {published}")
        os.replace(staging, destination)
        _write_pointer_no_regress(pointer, destination)
        print(json.dumps({"dataset_readiness": readiness}, ensure_ascii=False, sort_keys=True))
        return destination
    except Exception:
        if staging.exists():
            shutil.rmtree(staging)
        raise



def _build_corporate_actions_frame(
    *,
    market: pd.DataFrame,
    previous_dir: Path,
    target_codes: list[str],
    start: str,
    end: str,
    start_by_code: dict[str, str] | None = None,
    corporate_actions_fetcher: Callable[[str, str, str], pd.DataFrame] | None,
    errors_out: dict[str, str] | None = None,
    known_at: pd.Timestamp | None = None,
) -> pd.DataFrame:
    cols = [
        "ex_date",
        "security_code",
        "action_type",
        "cash_per_share",
        "split_ratio",
        "source",
        "known_at",
    ]
    capture_ts = known_at if known_at is not None else pd.Timestamp.now(tz="Asia/Shanghai")
    prev_path = previous_dir / "corporate_actions.parquet"
    prev_ca = pd.read_parquet(prev_path) if prev_path.exists() else pd.DataFrame(columns=cols)
    resolve_kwargs: dict[str, Any] = {
        "start": start,
        "end": end,
        "start_by_code": start_by_code,
        "fetcher": corporate_actions_fetcher,
    }
    if "known_at" in inspect.signature(resolve_corporate_actions_per_symbol).parameters:
        resolve_kwargs["known_at"] = capture_ts.isoformat()
    resolved_new, per_symbol_errors = resolve_corporate_actions_per_symbol(
        target_codes,
        market,
        **resolve_kwargs,
    )
    if errors_out is not None and per_symbol_errors:
        errors_out.update(per_symbol_errors)
    parts: list[pd.DataFrame] = []
    if not prev_ca.empty:
        prev_tagged = prev_ca.copy()
        prev_src = (
            prev_tagged["source"].astype(str)
            if "source" in prev_tagged.columns
            else pd.Series("", index=prev_tagged.index)
        )
        prev_tagged["_priority"] = prev_src.ne("derived_from_adj_factor").astype(int)
        parts.append(prev_tagged)
    if not resolved_new.empty:
        new_tagged = resolved_new.copy()
        new_src = (
            new_tagged["source"].astype(str)
            if "source" in new_tagged.columns
            else pd.Series("", index=new_tagged.index)
        )
        new_tagged["_priority"] = new_src.ne("derived_from_adj_factor").astype(int) * 2
        parts.append(new_tagged)
    if not parts:
        return pd.DataFrame(columns=cols)

    combined = pd.concat(parts, ignore_index=True)
    combined["ex_date"] = pd.to_datetime(combined["ex_date"]).dt.normalize()
    # Sort ascending by _priority so align_corporate_actions_ex_dates (which deduplicates
    # with keep="last") always lets freshly fetched authoritative records supersede prior
    # or derived_from_adj_factor rows even when ex_date shifts from T to T+1.
    combined = (
        combined.sort_values(["_priority", "ex_date", "security_code", "action_type"])
        .drop(columns=["_priority"])
        .reset_index(drop=True)
    )
    return align_corporate_actions_ex_dates(combined, market)

def _sync_instrument_master(
    old_instruments: pd.DataFrame,
    target_symbols: dict[str, tuple[str, str, str]],
    catalog_entries: dict[str, Any],
    market: pd.DataFrame,
) -> pd.DataFrame:
    existing_codes = set(old_instruments["security_code"].astype(str))
    new_rows: list[dict[str, object]] = []
    for code, (_, sleeve, tracking_index_id) in target_symbols.items():
        if code in existing_codes:
            continue
        code_market = market.loc[market["security_code"].astype(str).eq(code)]
        inferred_listing = (
            str(pd.to_datetime(code_market["trade_date"]).min().date())
            if not code_market.empty
            else "2018-01-02"
        )
        entry = catalog_entries.get(code)
        if entry is not None:
            new_rows.append(
                {
                    "security_code": code,
                    "listing_date": entry.listing_date or inferred_listing,
                    "delisting_date": entry.delisting_date,
                    "asset_type": entry.asset_type,
                    "product_type": entry.product_type,
                    "currency": entry.currency,
                    "sleeve": entry.sleeve,
                    "sector": entry.effective_sector,
                    "underlying_market_id": entry.effective_underlying_market_id,
                    "tracking_index_id": entry.tracking_index_id,
                    "tracking_index_code": entry.tracking_index_code,
                    "tracking_index_status": entry.tracking_index_status,
                    "clone_group_id": entry.clone_group_id,
                    "settlement_cycle": entry.settlement_cycle,
                    "cross_border": entry.cross_border,
                    "cash_equivalent": entry.cash_equivalent,
                }
            )
        else:
            new_rows.append(
                {
                    "security_code": code,
                    "listing_date": inferred_listing,
                    "delisting_date": None,
                    "asset_type": "etf",
                    "product_type": "commodity" if sleeve == "commodity" else "domestic_equity",
                    "currency": "CNY",
                    "sleeve": sleeve,
                    "sector": sleeve,
                    "underlying_market_id": tracking_index_id,
                    "tracking_index_id": tracking_index_id,
                    "tracking_index_code": None,
                    "tracking_index_status": "not_applicable",
                    "clone_group_id": code,
                    "settlement_cycle": "T+0" if sleeve == "commodity" else "T+1",
                    "cross_border": False,
                    "cash_equivalent": False,
                }
            )
    result = (
        old_instruments.copy()
        if not new_rows
        else pd.concat([old_instruments, pd.DataFrame(new_rows)], ignore_index=True)
    )
    has_catalog = any(entry is not None for entry in catalog_entries.values())
    if has_catalog:
        for col in (
            "product_type",
            "currency",
            "sector",
            "underlying_market_id",
            "settlement_cycle",
        ):
            if col not in result.columns:
                result[col] = None
        for idx, row in result.iterrows():
            code_str = str(row["security_code"])
            entry = catalog_entries.get(code_str)
            if entry is not None:
                cur_cycle = row.get("settlement_cycle")
                if pd.isna(cur_cycle) or not str(cur_cycle).strip():
                    result.at[idx, "settlement_cycle"] = entry.settlement_cycle
                if pd.isna(row.get("product_type")) or not str(row.get("product_type")).strip():
                    result.at[idx, "product_type"] = entry.product_type
                if pd.isna(row.get("currency")) or not str(row.get("currency")).strip():
                    result.at[idx, "currency"] = entry.currency
                if pd.isna(row.get("sector")) or not str(row.get("sector")).strip():
                    result.at[idx, "sector"] = entry.effective_sector
                if pd.isna(row.get("underlying_market_id")) or not str(
                    row.get("underlying_market_id")
                ).strip():
                    result.at[idx, "underlying_market_id"] = entry.effective_underlying_market_id
    elif "settlement_cycle" in result.columns:
        for idx, row in result.iterrows():
            if pd.isna(row["settlement_cycle"]) or not str(row["settlement_cycle"]).strip():
                sleeve_val = str(row.get("sleeve", ""))
                result.at[idx, "settlement_cycle"] = (
                    "T+0" if sleeve_val == "commodity" else "T+1"
                )
    return result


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
    *,
    failover_codes: set[str] | None = None,
) -> pd.DataFrame:
    """Keep the first capture timestamp unless provider values actually changed.

    For symbols fetched via a failover backup provider, overlap rows whose open/close
    (and adj_factor if present) match within 1e-6 keep the existing row (including old
    amount and old known_at) so cross-provider amount estimation differences never
    rewrite historical PIT timestamps.
    """
    keys = ["trade_date", "security_code"]
    required = {*keys, *MARKET_VALUE_COLUMNS, "known_at"}
    for label, frame in (("old", old), ("new", new)):
        missing = sorted(required - set(frame.columns))
        if missing:
            raise ValueError(f"{label} market frame missing columns: {missing}")

    old_norm = old.copy()
    old_norm["trade_date"] = pd.to_datetime(old_norm["trade_date"]).dt.normalize()
    updates = new.copy()
    updates["trade_date"] = pd.to_datetime(updates["trade_date"]).dt.normalize()

    for label, frame in (("old", old_norm), ("new", updates)):
        if frame.duplicated(keys).any():
            raise ValueError(f"{label} market frame contains duplicate keys")
        if frame["known_at"].isna().any():
            raise ValueError(f"{label} market frame contains missing known_at")

    failover_set = set(failover_codes or set())
    old_lookup = old_norm.set_index(keys)
    update_index = pd.MultiIndex.from_frame(updates[keys])
    matched = update_index.isin(old_lookup.index)
    if matched.any():
        matched_index = update_index[matched]
        previous = old_lookup.loc[matched_index]
        compare_cols = list(MARKET_VALUE_COLUMNS)
        price_only_cols = ["open", "close"]
        for field in ("adj_factor", "high", "low", "volume"):
            if field in old.columns and field in updates.columns:
                compare_cols.append(field)
                price_only_cols.append(field)
        current = updates.loc[matched, compare_cols].reset_index(drop=True)
        previous_values = previous.loc[:, compare_cols].reset_index(drop=True)
        codes_matched = updates.loc[matched, "security_code"].astype(str).reset_index(drop=True)
        is_failover = codes_matched.isin(failover_set)

        unchanged_same_src = pd.Series(True, index=current.index)
        for column in compare_cols:
            unchanged_same_src &= current[column].eq(previous_values[column]) | (
                current[column].isna() & previous_values[column].isna()
            )
        unchanged_failover = pd.Series(True, index=current.index)
        for column in price_only_cols:
            diff = (
                pd.to_numeric(current[column], errors="coerce")
                - pd.to_numeric(previous_values[column], errors="coerce")
            ).abs()
            unchanged_failover &= diff.le(1e-6) | (
                current[column].isna() & previous_values[column].isna()
            )

        unchanged = unchanged_same_src.where(~is_failover, unchanged_failover)
        matched_positions = updates.index[matched]
        unchanged_positions = matched_positions[unchanged.to_numpy()]
        previous_known_at = previous.loc[unchanged.to_numpy(), "known_at"].to_numpy()
        updates.loc[unchanged_positions, "known_at"] = previous_known_at
        failover_unchanged_mask = (is_failover & unchanged).to_numpy()
        if failover_unchanged_mask.any():
            fo_positions = matched_positions[failover_unchanged_mask]
            updates.loc[fo_positions, "amount"] = previous.loc[
                failover_unchanged_mask, "amount"
            ].to_numpy()
    return _replace_rows(old_norm, updates, keys)


def _parse_known_at_shanghai(series: pd.Series) -> pd.Series:
    """Parse known_at by localizing tz-naive timestamps to Asia/Shanghai before UTC conversion."""
    if isinstance(series.dtype, pd.DatetimeTZDtype):
        return series.dt.tz_convert("UTC").dt.tz_convert("Asia/Shanghai").dt.as_unit("us")
    if pd.api.types.is_datetime64_any_dtype(series.dtype):
        return (
            series.dt.tz_localize("Asia/Shanghai")
            .dt.tz_convert("UTC")
            .dt.tz_convert("Asia/Shanghai")
            .dt.as_unit("us")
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
        return parsed.dt.tz_localize("Asia/Shanghai").dt.as_unit("us")
    return parsed.dt.tz_convert("Asia/Shanghai").dt.as_unit("us")


def _normalize_known_at(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize PIT timestamps to one explicit Asia/Shanghai dtype."""
    if "known_at" not in frame.columns:
        return frame
    normalized = frame.copy()
    normalized["known_at"] = _parse_known_at_shanghai(normalized["known_at"])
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


_BUNDLE_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _bundle_sort_date(bundle_dir: Path) -> pd.Timestamp | None:
    match = _BUNDLE_DATE_RE.search(bundle_dir.name)
    if match:
        try:
            return pd.Timestamp(match.group(1)).normalize()
        except Exception:
            pass
    market_path = bundle_dir / "etf_market_daily.parquet"
    if market_path.is_file():
        try:
            dates = pd.read_parquet(market_path, columns=["trade_date"])["trade_date"]
            if not dates.empty:
                max_dt = pd.to_datetime(dates, errors="coerce").max()
                return None if pd.isna(max_dt) else pd.Timestamp(max_dt).normalize()
        except Exception:
            pass
    return None


def _pointer_is_newer(pointer: Path, candidate: Path) -> bool:
    if not pointer.is_file():
        return False
    try:
        raw = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not raw:
        return False
    existing = Path(raw)
    if not existing.is_absolute():
        existing = (pointer.parent / existing).resolve()
    else:
        existing = existing.resolve()
    if not existing.is_dir():
        return False
    candidate_resolved = candidate.resolve()
    if existing == candidate_resolved:
        return False
    existing_date = _bundle_sort_date(existing)
    candidate_date = _bundle_sort_date(candidate_resolved)
    if existing_date is not None and candidate_date is not None:
        return bool(existing_date > candidate_date)
    if existing_date is not None and candidate_date is None:
        return True
    if existing_date is None and candidate_date is not None:
        return False
    return existing.name > candidate_resolved.name


def _write_pointer_no_regress(pointer: Path, bundle: Path) -> None:
    if _pointer_is_newer(pointer, bundle):
        return
    _write_pointer(pointer, bundle)


def _write_pointer(pointer: Path, bundle: Path) -> None:
    pointer.parent.mkdir(parents=True, exist_ok=True)
    temporary = pointer.with_name(f".{pointer.name}.writing.{os.getpid()}")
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
    parser.add_argument(
        "--catalog-config", "--catalog", dest="catalog_config", type=Path, default=None
    )
    parser.add_argument("--universes", nargs="+", default=None)
    parser.add_argument(
        "--price-basis",
        choices=["raw_with_adj_factor", "qfq_legacy"],
        default=None,
    )
    parser.add_argument("--backfill-start", default=None)
    parser.add_argument(
        "--allow-intraday",
        action="store_true",
        help="override the 15:05 Asia/Shanghai post-close guard (for testing only)",
    )
    parser.add_argument(
        "--engine",
        choices=["auto", "qdata", "legacy"],
        default="auto",
        help="data update engine (default: auto -> qdata when installed, else legacy)",
    )
    args = parser.parse_args()
    mode = (args.engine or os.environ.get("ETF_ADMISSION_DATA_ENGINE", "auto")).strip().lower()
    use_qdata = mode == "qdata"
    if mode == "auto":
        try:
            import qdata.export.etf_bundle  # noqa: F401

            use_qdata = True
        except ImportError:
            use_qdata = False
    if use_qdata:
        from qdata.export.etf_bundle import update_etf_pit_bundle

        _assert_post_close_cutoff(
            pd.Timestamp(args.target_date),
            now=pd.Timestamp.now(tz="Asia/Shanghai"),
            allow_intraday=args.allow_intraday,
        )
        out = update_etf_pit_bundle(
            args.previous,
            args.output_root,
            args.target_date,
            pointer=args.pointer,
            backfill_start=args.backfill_start,
            price_basis=args.price_basis or "raw_with_adj_factor",
        )
        print(out)
        return
    print(
        update_bundle(
            args.previous,
            args.output_root,
            args.target_date,
            args.pointer,
            args.source_config,
            universe_config=args.universe_config,
            universes=args.universes,
            catalog_config=args.catalog_config,
            price_basis=args.price_basis,
            backfill_start=args.backfill_start,
            allow_intraday=args.allow_intraday,
        )
    )


if __name__ == "__main__":
    main()
