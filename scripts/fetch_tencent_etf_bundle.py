#!/usr/bin/env python3
"""Build an external ETF data bundle from public daily endpoints.

This is a data-machine utility, not an admission-time provider.  It writes a
new directory only; the admission machine consumes the resulting immutable
bundle through ``ParquetETFProvider`` and a verified manifest.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pandas as pd

from etf_strategy_admission.core.io import _reject_json_constant
from etf_strategy_admission.data.bundle import verify_bundle_manifest, write_bundle_manifest
from etf_strategy_admission.data.fetchers import (
    EastmoneyKlineFetcher,
    FailoverMarketDataFetcher,
    InstrumentCatalogEntry,
    TencentFqklineFetcher,
    align_corporate_actions_ex_dates,
    derive_corporate_actions_from_adj_factor,
    fetch_corporate_actions,
    fetch_dual_basis_daily,
    resolve_catalog_entries,
    resolve_universe_symbols,
    to_tencent_symbol,
)
from etf_strategy_admission.data.fetchers.failover import (
    resolve_corporate_actions_per_symbol,
)
from etf_strategy_admission.data.source_adapters import source_catalog

logger = logging.getLogger(__name__)

SYMBOLS = {
    "510300.SH": ("sh510300", "broad_style", "CSI300"),
    "510500.SH": ("sh510500", "broad_style", "CSI500"),
    "159915.SZ": ("sz159915", "broad_style", "GEM"),
    "512100.SH": ("sh512100", "broad_style", "CSI1000"),
    "512010.SH": ("sh512010", "sector_theme", "MEDICAL"),
    "512880.SH": ("sh512880", "sector_theme", "SECURITIES"),
    "518880.SH": ("sh518880", "commodity", "GOLD"),
}
TRACKING_INDEXES = {
    "510300.SH": ("sh000300", "000300.SH", "CSI300"),
    "510500.SH": ("sh000905", "000905.SH", "CSI500"),
    "159915.SZ": ("sz399006", "399006.SZ", "GEM"),
    "512100.SH": ("sh000852", "000852.SH", "CSI1000"),
    "512010.SH": ("sh000913", "000913.SH", "CSI300_HEALTHCARE"),
    "512880.SH": ("sz399975", "399975.SZ", "CSI_ALL_SECURITIES"),
}
START = "2018-01-01"
END = "2026-07-31"
REGIME_RULE_VERSION = "csi300_close_vs_sma200_v1"
NAV_SOURCE_VERSION = "eastmoney_fund_etf_fund_info_em_v2"
TENCENT_ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
EASTMONEY_ENDPOINT = "https://api.fund.eastmoney.com/f10/lsjz"
DEFAULT_EASTMONEY_KLINE_ENDPOINT = "https://push2his.eastmoney.com/api/qt/stock/kline/get"


def fetch_daily(
    symbol: str,
    start: str,
    end: str,
    *,
    pause: float = 0.15,
    include_ohlc: bool = False,
    endpoint: str = TENCENT_ENDPOINT,
    adjust: str = "qfq",
) -> pd.DataFrame:
    """Fetch daily rows by walking backward in 500-row pages."""
    rows: list[list[object]] = []
    cursor = pd.Timestamp(end)
    first = pd.Timestamp(start)
    while cursor >= first:
        if adjust == "none":
            param = f"{symbol},day,{first.date()},{cursor.date()},500,bfq"
        else:
            param = f"{symbol},day,{first.date()},{cursor.date()},500,{adjust}"
        url = endpoint + "?" + urllib.parse.urlencode({"param": param})
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response, parse_constant=_reject_json_constant)
        data = payload.get("data", {}).get(symbol, {})
        if adjust == "none":
            page = data.get("day") or []
        elif adjust == "hfq":
            hfq_page = data.get("hfqday")
            if hfq_page:
                page = hfq_page
            elif data.get("qfqday"):
                raise RuntimeError(
                    f"Tencent missing hfqday for {symbol} while qfqday exists; "
                    "refusing silent fallback to unadjusted day"
                )
            else:
                page = data.get("day") or []
        else:
            page = data.get("qfqday") or data.get("day") or []
        if not page:
            break
        page = [row[:6] for row in page if isinstance(row, (list, tuple)) and len(row) >= 6]
        if not page:
            break
        rows.extend(page)
        oldest = pd.Timestamp(str(page[0][0]))
        next_cursor = oldest - pd.Timedelta(days=1)
        if oldest <= first or len(page) < 500 or next_cursor >= cursor:
            break
        cursor = next_cursor
        time.sleep(pause)
    if not rows:
        raise RuntimeError(f"Tencent returned no daily rows for {symbol}")
    frame = pd.DataFrame(rows, columns=["trade_date", "open", "close", "high", "low", "volume"])
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    for column in ["open", "close", "high", "low", "volume"]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["amount"] = (frame["volume"] * 100.0 * frame["close"]).round(2)
    frame = frame.dropna(subset=["trade_date", "open", "close", "amount"])
    columns = (
        ["trade_date", "open", "close", "high", "low", "volume", "amount"]
        if include_ohlc
        else ["trade_date", "open", "close", "amount"]
    )
    return frame.loc[
        frame["trade_date"].between(pd.Timestamp(start), pd.Timestamp(end)),
        columns,
    ].drop_duplicates("trade_date").sort_values("trade_date")


def selected_nav_codes(universe_config: Path | None) -> set[str] | None:
    """Scope optional NAV requests to the configured paper universe, or all by default."""
    name = os.environ.get("ETF_ADMISSION_NAV_UNIVERSE", "").strip()
    if not name:
        return None
    if universe_config is None:
        raise ValueError("Scoped NAV requires a universe registry")
    return set(resolve_universe_symbols(universe_config, [name]).tradable_codes)


def fetch_nav(
    fund_code: str,
    start: str,
    end: str,
    *,
    pause: float = 0.15,
    endpoint: str = EASTMONEY_ENDPOINT,
) -> pd.DataFrame:
    """Fetch published unit NAV history from Eastmoney's public fund endpoint."""
    rows: list[dict[str, object]] = []
    page = 1
    seen_page_keys: set[tuple[str, str]] = set()
    while True:
        query = urllib.parse.urlencode(
            {
                "fundCode": fund_code.split(".", maxsplit=1)[0],
                "pageIndex": page,
                "pageSize": 100,
                "startDate": start,
                "endDate": end,
            }
        )
        url = endpoint + "?" + query
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": f"https://fund.eastmoney.com/{fund_code.split('.', maxsplit=1)[0]}.html",
            },
        )
        payload = None
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    payload = json.load(response, parse_constant=_reject_json_constant)
                break
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
        if payload is None:
            if last_exc is not None:
                raise last_exc
            raise RuntimeError(f"NAV fetch failed: {fund_code}")
        data = payload.get("Data") or {}
        page_rows = data.get("LSJZList") or []
        if not page_rows:
            break
        page_key = (str(page_rows[0].get("FSRQ", "")), str(page_rows[-1].get("FSRQ", "")))
        if page_key in seen_page_keys:
            raise RuntimeError(f"Eastmoney repeated NAV page for {fund_code}: {page_key}")
        seen_page_keys.add(page_key)
        rows.extend(page_rows)
        page += 1
        if page > 500:
            raise RuntimeError(f"Eastmoney NAV pagination exceeded safety limit for {fund_code}")
        time.sleep(pause)
    if not rows:
        raise RuntimeError(f"Eastmoney returned no NAV rows for {fund_code}")
    frame = pd.DataFrame(rows)
    frame = frame.rename(columns={"FSRQ": "trade_date", "DWJZ": "nav"})
    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
    frame["nav"] = pd.to_numeric(frame["nav"], errors="coerce")
    frame = frame.dropna(subset=["trade_date", "nav"])
    frame = frame.loc[frame["trade_date"].between(pd.Timestamp(start), pd.Timestamp(end))]
    frame = frame.drop_duplicates("trade_date").sort_values("trade_date")
    frame.insert(1, "security_code", fund_code)
    frame["iopv"] = float("nan")
    frame["nav_source"] = NAV_SOURCE_VERSION
    return frame[["trade_date", "security_code", "nav", "iopv", "nav_source"]]


def resolve_target_symbols(
    *,
    universe_config: Path | None = None,
    universes: list[str] | None = None,
    catalog_config: Path | None = None,
) -> tuple[dict[str, tuple[str, str, str]], str | None]:
    if universe_config is None:
        return dict(SYMBOLS), None
    if catalog_config is not None:
        entries, plan, _ = resolve_catalog_entries(universe_config, catalog_config, universes)
        resolved = {
            code: (to_tencent_symbol(code), entry.sleeve, entry.tracking_index_id)
            for code, entry in entries.items()
        }
        return resolved, plan.registry_digest
    plan = resolve_universe_symbols(universe_config, universes)
    resolved = {}
    for code in plan.tradable_codes:
        if code in SYMBOLS:
            resolved[code] = SYMBOLS[code]
        else:
            resolved[code] = (to_tencent_symbol(code), "universe_etf", code)
    return resolved, plan.registry_digest


def resolve_target_catalog(
    *,
    universe_config: Path | None = None,
    universes: list[str] | None = None,
    catalog_config: Path | None = None,
) -> tuple[
    dict[str, InstrumentCatalogEntry | None],
    dict[str, tuple[str, str, str]],
    dict[str, tuple[str, str, str]],
    str | None,
    str | None,
]:
    """Resolve symbols, optional catalog entries, and tracking index mappings."""
    if universe_config is not None and catalog_config is not None:
        entries, plan, catalog = resolve_catalog_entries(universe_config, catalog_config, universes)
        symbols_map = {
            code: (to_tencent_symbol(code), entry.sleeve, entry.tracking_index_id)
            for code, entry in entries.items()
        }
        tracking_map: dict[str, tuple[str, str, str]] = {}
        for code, entry in entries.items():
            if entry.tracking_index is not None:
                ti = entry.tracking_index
                tracking_map[code] = (to_tencent_symbol(ti.code), ti.code, ti.index_id)
        return (
            {code: entry for code, entry in entries.items()},
            symbols_map,
            tracking_map,
            plan.registry_digest,
            catalog.digest,
        )
    symbols_map, universe_digest = resolve_target_symbols(
        universe_config=universe_config, universes=universes
    )
    tracking_map = {
        code: TRACKING_INDEXES[code] for code in symbols_map if code in TRACKING_INDEXES
    }
    return (
        {code: None for code in symbols_map},
        symbols_map,
        tracking_map,
        universe_digest,
        None,
    )


def _canonical_index_code(code: str) -> str:
    base, _, suffix = code.strip().upper().partition(".")
    if suffix in {"SH", "XSHG"}:
        return f"{base}.XSHG"
    if suffix in {"SZ", "XSHE"}:
        return f"{base}.XSHE"
    return code.strip().upper()


def _short_index_code(code: str) -> str:
    base, _, suffix = code.strip().upper().partition(".")
    if suffix in {"SH", "XSHG"}:
        return f"{base}.SH"
    if suffix in {"SZ", "XSHE"}:
        return f"{base}.SZ"
    return code.strip().upper()


def write_bundle(
    output: Path,
    start: str,
    end: str,
    *,
    source_config: Path | None = None,
    universe_config: Path | None = None,
    universes: list[str] | None = None,
    catalog_config: Path | None = None,
    enable_failover: bool = True,
    price_basis: str = "raw_with_adj_factor",
    failover_fetcher: FailoverMarketDataFetcher | None = None,
    write_manifest: bool = True,
    corporate_actions_fetcher: Callable[[str, str, str], pd.DataFrame] | None = None,
    skip_nav: bool = False,
) -> None:
    if price_basis not in {"raw_with_adj_factor", "qfq_legacy"}:
        raise ValueError(f"unsupported price_basis: {price_basis}")
    if output.exists():
        if not output.is_dir() or any(output.iterdir()):
            raise FileExistsError(f"refusing to overwrite non-empty bundle: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = output.parent / f".staging-{output.name}-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        endpoints = {"tencent_fqkline": TENCENT_ENDPOINT, "eastmoney_nav": EASTMONEY_ENDPOINT}
        eastmoney_kline_endpoint: str | None = None
        if source_config is not None:
            catalog = source_catalog(source_config)
            for source_id in endpoints:
                configured = catalog.get(source_id)
                if configured is None:
                    raise ValueError(f"source config missing required adapter: {source_id}")
                endpoints[source_id] = str(configured["endpoint"])
            if "eastmoney_kline" in catalog:
                eastmoney_kline_endpoint = str(catalog["eastmoney_kline"]["endpoint"])

        if failover_fetcher is not None:
            failover = failover_fetcher
        else:
            fetchers = [TencentFqklineFetcher(endpoint=endpoints["tencent_fqkline"])]
            if enable_failover:
                fetchers.append(
                    EastmoneyKlineFetcher(
                        endpoint=eastmoney_kline_endpoint or DEFAULT_EASTMONEY_KLINE_ENDPOINT
                    )
                )
            failover = FailoverMarketDataFetcher(fetchers)

        catalog_entries, target_symbols, tracking_indexes, universe_digest, catalog_digest = (
            resolve_target_catalog(
                universe_config=universe_config,
                universes=universes,
                catalog_config=catalog_config,
            )
        )
        signal_only_codes: tuple[str, ...] = ()
        if universe_config is not None:
            signal_only_codes = resolve_universe_symbols(
                universe_config, universes
            ).signal_only_codes

        market: list[pd.DataFrame] = []
        nav_frames: list[pd.DataFrame] = []
        instruments: list[dict[str, object]] = []
        source_audit: dict[str, dict[str, object]] = {}
        nav_codes = selected_nav_codes(universe_config)
        for security_code, (symbol, sleeve, tracking_index_id) in target_symbols.items():
            if price_basis == "raw_with_adj_factor":
                fetched = fetch_dual_basis_daily(
                    failover, security_code, start, end, include_ohlc=True
                )
                frame = fetched.frame.copy()
                source_audit[security_code] = {
                    "source_id": fetched.source_id,
                    "failover_used": fetched.failover_used,
                    "retries": fetched.retries,
                    "warnings": list(fetched.warnings),
                }
            elif enable_failover and (universe_config is not None or failover_fetcher is not None):
                fetched = failover.fetch_daily(security_code, start, end, adjust="qfq")
                frame = fetched.frame.copy()
                source_audit[security_code] = {
                    "source_id": fetched.source_id,
                    "failover_used": fetched.failover_used,
                    "retries": fetched.retries,
                    "warnings": list(fetched.warnings),
                }
            else:
                frame = fetch_daily(symbol, start, end, endpoint=endpoints["tencent_fqkline"])
                source_audit[security_code] = {
                    "source_id": "tencent_fqkline",
                    "failover_used": False,
                    "retries": 0,
                    "warnings": [],
                }
            frame.insert(1, "security_code", security_code)
            market.append(frame)
            if not skip_nav and (nav_codes is None or security_code in nav_codes):
                try:
                    nav_frames.append(
                        fetch_nav(security_code, start, end, endpoint=endpoints["eastmoney_nav"])
                    )
                except Exception as exc:
                    source_audit[security_code]["nav_warning"] = (
                        f"{type(exc).__name__}: {exc}"[:300]
                    )
            entry = catalog_entries.get(security_code)
            if entry is not None:
                instruments.append(
                    {
                        "security_code": security_code,
                        "listing_date": entry.listing_date or str(frame["trade_date"].min().date()),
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
                instruments.append(
                    {
                        "security_code": security_code,
                        "listing_date": str(frame["trade_date"].min().date()),
                        "delisting_date": None,
                        "asset_type": "etf",
                        "product_type": "commodity" if sleeve == "commodity" else "domestic_equity",
                        "currency": "CNY",
                        "sleeve": sleeve,
                        "sector": sleeve,
                        "underlying_market_id": tracking_index_id,
                        "tracking_index_id": tracking_index_id,
                        "tracking_index_code": tracking_indexes.get(
                            security_code, (None, None, None)
                        )[1],
                        "tracking_index_status": (
                            "required" if security_code in tracking_indexes else "not_applicable"
                        ),
                        "clone_group_id": security_code,
                        "settlement_cycle": "T+0" if sleeve == "commodity" else "T+1",
                        "cross_border": False,
                        "cash_equivalent": False,
                    }
                )
        market_df = pd.concat(market, ignore_index=True)
        pd.DataFrame(instruments).to_parquet(staging / "instrument_master.parquet", index=False)
        market_df.to_parquet(staging / "etf_market_daily.parquet", index=False)
        nav_df = (
            pd.concat(nav_frames, ignore_index=True)
            if nav_frames
            else pd.DataFrame(columns=["trade_date", "security_code", "nav", "iopv", "nav_source"])
        )
        nav_df.to_parquet(staging / "nav_iopv.parquet", index=False)

        ca_errors: dict[str, str] = {}
        if price_basis == "raw_with_adj_factor":
            ca_fetcher = (
                corporate_actions_fetcher
                if corporate_actions_fetcher is not None
                else (fetch_corporate_actions if failover_fetcher is None else None)
            )
            if ca_fetcher is None:
                ca_df = derive_corporate_actions_from_adj_factor(market_df)
            else:
                ca_df, ca_errors = resolve_corporate_actions_per_symbol(
                    sorted(target_symbols),
                    market_df,
                    start=start,
                    end=end,
                    fetcher=ca_fetcher,
                )
                if not ca_df.empty:
                    ca_df = align_corporate_actions_ex_dates(ca_df, market_df)
            ca_df.to_parquet(staging / "corporate_actions.parquet", index=False)

        benchmark_res = failover.fetch_daily(
            "000300.SH", start, end, include_ohlc=True, adjust="none"
        )
        benchmark_full = benchmark_res.frame.sort_values("trade_date").reset_index(drop=True)
        index_cols = [
            c for c in ("trade_date", "high", "low", "close") if c in benchmark_full.columns
        ]
        index_market_frames: list[pd.DataFrame] = [
            benchmark_full[index_cols].assign(security_code="000300.XSHG")
        ]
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
        index_warnings: dict[str, str] = {}
        for canonical_code, fetch_code in sorted(extra_index_targets.items()):
            try:
                extra_res = failover.fetch_daily(
                    fetch_code, start, end, include_ohlc=True, adjust="none"
                )
                extra_df = extra_res.frame.sort_values("trade_date").reset_index(drop=True)
                extra_cols = [
                    c for c in ("trade_date", "high", "low", "close") if c in extra_df.columns
                ]
                index_market_frames.append(
                    extra_df[extra_cols].assign(security_code=canonical_code)
                )
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"[:300]
                logger.warning(
                    "Failed to fetch extra index %s (%s): %s",
                    canonical_code,
                    fetch_code,
                    err_msg,
                )
                index_warnings[canonical_code] = err_msg
                continue
        pd.concat(index_market_frames, ignore_index=True).to_parquet(
            staging / "index_market_daily.parquet", index=False
        )
        benchmark = benchmark_full[["trade_date", "close"]].copy()
        benchmark["benchmark_return"] = benchmark["close"].pct_change(fill_method=None).fillna(0.0)
        benchmark["benchmark_id"] = "etf_composite_benchmark_v1"
        benchmark[["trade_date", "benchmark_id", "benchmark_return"]].to_parquet(
            staging / "benchmark_returns.parquet", index=False
        )

        tracking_frames: list[pd.DataFrame] = []
        tracking_warnings: dict[str, str] = {}
        for security_code, (index_symbol, index_code, index_id) in tracking_indexes.items():
            try:
                index_res = failover.fetch_daily(index_code, start, end, adjust="none")
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"[:300]
                logger.warning(
                    "Failed to fetch tracking index %s for %s: %s",
                    index_code,
                    security_code,
                    err_msg,
                )
                tracking_warnings[security_code] = err_msg
                continue
            index = index_res.frame[["trade_date", "close"]].copy()
            index["trade_date"] = pd.to_datetime(index["trade_date"]).dt.normalize()
            index = (
                index.drop_duplicates(subset=["trade_date"], keep="last")
                .sort_values("trade_date")
                .reset_index(drop=True)
            )
            returns = index["close"].pct_change(fill_method=None).fillna(0.0)
            tracking_frames.append(
                pd.DataFrame(
                    {
                        "trade_date": index["trade_date"],
                        "security_code": security_code,
                        "benchmark_id": index_code,
                        "benchmark_return": returns,
                        "benchmark_source": f"{index_res.source_id}:{index_symbol}",
                        "tracking_index_id": index_id,
                    }
                )
            )
        tracking_df = (
            pd.concat(tracking_frames, ignore_index=True)
            if tracking_frames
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
        tracking_df.to_parquet(staging / "tracking_benchmark_returns.parquet", index=False)
        benchmark["sma_200"] = benchmark["close"].rolling(200, min_periods=1).mean()
        benchmark["regime_id"] = benchmark.apply(
            lambda row: (
                "warmup"
                if int(row.name) < 199
                else ("risk_on" if float(row["close"]) >= float(row["sma_200"]) else "risk_off")
            ),
            axis=1,
        )
        benchmark[["trade_date", "regime_id"]].to_parquet(
            staging / "regime_daily.parquet", index=False
        )

        (staging / "fetch_audit.json").write_text(
            json.dumps(
                {
                    "universe_registry_digest": universe_digest,
                    "instrument_catalog_digest": catalog_digest,
                    "price_basis": price_basis,
                    "symbol_count": len(target_symbols),
                    "sources": source_audit,
                    "corporate_action_errors": ca_errors,
                    "index_warnings": index_warnings,
                    "tracking_warnings": tracking_warnings,
                },
                indent=2,
                sort_keys=True,
                allow_nan=False,
            ),
            encoding="utf-8",
        )

        if write_manifest:
            write_bundle_manifest(
                staging,
                source_provider="tencent_fqkline+eastmoney_kline+eastmoney_nav",
                source_version=f"{end}/{price_basis}+{REGIME_RULE_VERSION}+{NAV_SOURCE_VERSION}",
                bundle_id=f"etf_daily_{end}",
                adjustment_policy=(
                    "Raw OHLCV for execution/accounting + adj_factor for HFQ signals "
                    "+ corporate_actions"
                    if price_basis == "raw_with_adj_factor"
                    else "Tencent qfq OHLC; Eastmoney published unit NAV"
                ),
                price_basis=price_basis,
            )
            published = verify_bundle_manifest(staging)
            if published["status"] != "PASS":
                raise ValueError(f"published bundle verification failed: {published}")
        os.replace(staging, output)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise




def _qdata_exporter_available() -> bool:
    try:
        import qdata.export.etf_bundle  # noqa: F401
    except ImportError:
        return False
    return True


def _resolve_engine(engine: str | None = None) -> str:
    mode = (engine or os.environ.get("ETF_ADMISSION_DATA_ENGINE", "auto")).strip().lower()
    if mode == "qdata":
        return "qdata"
    if mode == "legacy":
        return "legacy"
    return "qdata" if _qdata_exporter_available() else "legacy"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", default=START)
    parser.add_argument("--end", default=END)
    parser.add_argument(
        "--source-config",
        type=Path,
        default=None,
        help="optional config/data_sources.yaml; validates and supplies provider endpoints",
    )
    parser.add_argument(
        "--universe-config",
        type=Path,
        default=None,
        help="optional universe_memberships.yaml to resolve tradable ETF symbols",
    )
    parser.add_argument(
        "--catalog-config",
        "--catalog",
        dest="catalog_config",
        type=Path,
        default=None,
        help="optional config/instrument_catalog.yaml for ETF metadata and tracking indexes",
    )
    parser.add_argument(
        "--universes",
        nargs="+",
        default=None,
        help="universe names to include from --universe-config (default: all)",
    )
    parser.add_argument(
        "--price-basis",
        choices=["raw_with_adj_factor", "qfq_legacy"],
        default="raw_with_adj_factor",
        help="price adjustment basis (default: raw_with_adj_factor)",
    )
    parser.add_argument(
        "--skip-nav",
        action="store_true",
        help="skip optional Eastmoney NAV pagination (writes empty nav_iopv table)",
    )
    parser.add_argument(
        "--engine",
        choices=["auto", "qdata", "legacy"],
        default="auto",
        help="data export engine (default: auto -> qdata when installed, else legacy)",
    )
    args = parser.parse_args()
    if _resolve_engine(args.engine) == "qdata":
        from qdata.export.etf_bundle import export_etf_pit_bundle

        resolved_symbols = resolve_target_symbols(
            universe_config=args.universe_config,
            universes=args.universes,
            catalog_config=args.catalog_config,
        )
        export_etf_pit_bundle(
            args.output,
            symbols=sorted(resolved_symbols.keys()),
            start=args.start,
            end=args.end,
            catalog_config=args.catalog_config,
            price_basis=args.price_basis,
            skip_nav=args.skip_nav,
        )
        print(args.output)
        return
    write_bundle(
        args.output,
        args.start,
        args.end,
        source_config=args.source_config,
        universe_config=args.universe_config,
        universes=args.universes,
        catalog_config=args.catalog_config,
        price_basis=args.price_basis,
        skip_nav=args.skip_nav,
    )
    print(args.output)


if __name__ == "__main__":
    main()
