#!/usr/bin/env python3
"""Build an external ETF data bundle from Tencent's public daily endpoint.

This is a data-machine utility, not an admission-time provider.  It writes a
new directory only; the admission machine consumes the resulting immutable
bundle through ``ParquetETFProvider`` and a verified manifest.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pandas as pd

from etf_strategy_admission.data.fetchers import (
    EastmoneyKlineFetcher,
    FailoverMarketDataFetcher,
    TencentFqklineFetcher,
    resolve_universe_symbols,
    to_tencent_symbol,
)
from etf_strategy_admission.data.source_adapters import source_catalog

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
# v2 records the paginated-history behavior (the endpoint caps a response at
# 20 rows even when a larger page size is requested).  Keep this version in
# every emitted row so a bundle can be reproduced and audited independently.
NAV_SOURCE_VERSION = "eastmoney_fund_etf_fund_info_em_v2"
TENCENT_ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
EASTMONEY_ENDPOINT = "https://api.fund.eastmoney.com/f10/lsjz"


def fetch_daily(
    symbol: str,
    start: str,
    end: str,
    *,
    pause: float = 0.15,
    include_ohlc: bool = False,
    endpoint: str = TENCENT_ENDPOINT,
) -> pd.DataFrame:
    """Fetch all qfq daily rows by walking backward in 500-row pages."""
    rows: list[list[object]] = []
    cursor = pd.Timestamp(end)
    first = pd.Timestamp(start)
    while cursor >= first:
        param = f"{symbol},day,{first.date()},{cursor.date()},500,qfq"
        url = endpoint + "?" + urllib.parse.urlencode(
            {"param": param}
        )
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
        data = payload.get("data", {}).get(symbol, {})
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


def fetch_nav(
    fund_code: str,
    start: str,
    end: str,
    *,
    pause: float = 0.15,
    endpoint: str = EASTMONEY_ENDPOINT,
) -> pd.DataFrame:
    """Fetch published unit NAV history from Eastmoney's public fund endpoint.

    The endpoint returns publication-date NAV, not intraday IOPV.  The output
    therefore keeps ``iopv`` explicitly null; callers must not treat NAV as an
    IOPV substitute.
    """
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
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
        data = payload.get("Data") or {}
        page_rows = data.get("LSJZList") or []
        if not page_rows:
            break
        page_key = (str(page_rows[0].get("FSRQ", "")), str(page_rows[-1].get("FSRQ", "")))
        if page_key in seen_page_keys:
            raise RuntimeError(f"Eastmoney repeated NAV page for {fund_code}: {page_key}")
        seen_page_keys.add(page_key)
        rows.extend(page_rows)
        # The endpoint currently caps responses at 20 rows and omits a
        # reliable total count even when pageSize=100 is requested.  Continue
        # until an empty page; stopping at page one would silently create a
        # short, recent-only NAV history.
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
) -> tuple[dict[str, tuple[str, str, str]], str | None]:
    if universe_config is None:
        return dict(SYMBOLS), None
    plan = resolve_universe_symbols(universe_config, universes)
    resolved: dict[str, tuple[str, str, str]] = {}
    for code in plan.tradable_codes:
        if code in SYMBOLS:
            resolved[code] = SYMBOLS[code]
        else:
            resolved[code] = (to_tencent_symbol(code), "universe_etf", code)
    return resolved, plan.registry_digest


def write_bundle(
    output: Path,
    start: str,
    end: str,
    *,
    source_config: Path | None = None,
    universe_config: Path | None = None,
    universes: list[str] | None = None,
    enable_failover: bool = True,
) -> None:
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f"refusing to overwrite non-empty bundle: {output}")
    output.mkdir(parents=True, exist_ok=True)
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

    fetchers = [TencentFqklineFetcher(endpoint=endpoints["tencent_fqkline"])]
    if enable_failover:
        fetchers.append(
            EastmoneyKlineFetcher(
                endpoint=eastmoney_kline_endpoint
                or "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            )
        )
    failover = FailoverMarketDataFetcher(fetchers)
    target_symbols, universe_digest = resolve_target_symbols(
        universe_config=universe_config, universes=universes
    )

    market: list[pd.DataFrame] = []
    nav_frames: list[pd.DataFrame] = []
    instruments: list[dict[str, object]] = []
    source_audit: dict[str, dict[str, object]] = {}
    for security_code, (symbol, sleeve, tracking_index_id) in target_symbols.items():
        if enable_failover and universe_config is not None:
            fetched = failover.fetch_daily(security_code, start, end)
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
        nav_frames.append(
            fetch_nav(security_code, start, end, endpoint=endpoints["eastmoney_nav"])
        )
        instruments.append(
            {
                "security_code": security_code,
                "listing_date": str(frame["trade_date"].min().date()),
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": sleeve,
                "tracking_index_id": tracking_index_id,
                "tracking_index_code": TRACKING_INDEXES.get(security_code, (None, None, None))[1],
                "tracking_index_status": (
                    "mapped" if security_code in TRACKING_INDEXES else "not_applicable"
                ),
                "clone_group_id": security_code,
                "cross_border": False,
                "cash_equivalent": False,
            }
        )
    if universe_digest is not None:
        (output / "fetch_audit.json").write_text(
            json.dumps(
                {
                    "universe_registry_digest": universe_digest,
                    "symbol_count": len(target_symbols),
                    "sources": source_audit,
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
    pd.DataFrame(instruments).to_parquet(output / "instrument_master.parquet", index=False)
    pd.concat(market, ignore_index=True).to_parquet(
        output / "etf_market_daily.parquet", index=False
    )
    pd.concat(nav_frames, ignore_index=True).to_parquet(output / "nav_iopv.parquet", index=False)

    benchmark = fetch_daily("sh000300", start, end, endpoint=endpoints["tencent_fqkline"])
    benchmark = benchmark[["trade_date", "close"]].sort_values("trade_date").reset_index(drop=True)
    benchmark["benchmark_return"] = benchmark["close"].pct_change(fill_method=None)
    # A frozen run needs a benchmark row for every evaluation session.  The
    # first in-range observation has no prior close inside the bundle; encode
    # that boundary return explicitly as zero rather than dropping the date.
    benchmark["benchmark_return"] = benchmark["benchmark_return"].fillna(0.0)
    benchmark["benchmark_id"] = "etf_composite_benchmark_v1"
    benchmark[["trade_date", "benchmark_id", "benchmark_return"]].to_parquet(
        output / "benchmark_returns.parquet", index=False
    )

    tracking_frames: list[pd.DataFrame] = []
    for security_code, (index_symbol, index_code, index_id) in TRACKING_INDEXES.items():
        index = fetch_daily(index_symbol, start, end, endpoint=endpoints["tencent_fqkline"])
        index = index[["trade_date", "close"]].sort_values("trade_date").reset_index(drop=True)
        returns = index["close"].pct_change(fill_method=None).fillna(0.0)
        tracking_frames.append(
            pd.DataFrame(
                {
                    "trade_date": index["trade_date"],
                    "security_code": security_code,
                    "benchmark_id": index_code,
                    "benchmark_return": returns,
                    "benchmark_source": f"tencent_fqkline:{index_symbol}",
                    "tracking_index_id": index_id,
                }
            )
        )
    pd.concat(tracking_frames, ignore_index=True).to_parquet(
        output / "tracking_benchmark_returns.parquet", index=False
    )
    # Regime is a review-only grouping, never a strategy factor.  The rule is
    # frozen in the bundle source version so a later run cannot silently alter
    # historical regime labels.
    benchmark["sma_200"] = benchmark["close"].rolling(200, min_periods=1).mean()
    benchmark["regime_id"] = benchmark.apply(
        lambda row: (
            "warmup"
            if int(row.name) < 199
            else ("risk_on" if float(row["close"]) >= float(row["sma_200"]) else "risk_off")
        ),
        axis=1,
    )
    benchmark[["trade_date", "regime_id"]].to_parquet(output / "regime_daily.parquet", index=False)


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
        "--universes",
        nargs="+",
        default=None,
        help="universe names to include from --universe-config (default: all)",
    )
    args = parser.parse_args()
    write_bundle(
        args.output,
        args.start,
        args.end,
        source_config=args.source_config,
        universe_config=args.universe_config,
        universes=args.universes,
    )
    print(args.output)


if __name__ == "__main__":
    main()
