"""Primary/secondary ETF market data fetchers with exponential-backoff failover (F-03)."""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pandas as pd

from .base import (
    FetchResult,
    MarketDataFetcher,
    to_eastmoney_secid,
    to_tencent_symbol,
    validate_price_continuity,
)

DEFAULT_TENCENT_ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
DEFAULT_EASTMONEY_KLINE_ENDPOINT = "https://push2his.eastmoney.com/api/qt/stock/kline/get"


class TencentFqklineFetcher:
    source_id = "tencent_fqkline"

    def __init__(
        self,
        *,
        endpoint: str = DEFAULT_TENCENT_ENDPOINT,
        pause: float = 0.15,
        timeout: float = 30.0,
    ) -> None:
        self.endpoint = endpoint
        self.pause = pause
        self.timeout = timeout

    def fetch_daily(
        self,
        security_code: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
    ) -> pd.DataFrame:
        symbol = to_tencent_symbol(security_code)
        rows: list[list[object]] = []
        cursor = pd.Timestamp(end)
        first = pd.Timestamp(start)
        while cursor >= first:
            param = f"{symbol},day,{first.date()},{cursor.date()},500,qfq"
            url = self.endpoint + "?" + urllib.parse.urlencode({"param": param})
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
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
            if self.pause > 0:
                time.sleep(self.pause)
        if not rows:
            raise RuntimeError(f"Tencent returned no daily rows for {security_code}")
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
        return (
            frame.loc[
                frame["trade_date"].between(pd.Timestamp(start), pd.Timestamp(end)),
                columns,
            ]
            .drop_duplicates("trade_date")
            .sort_values("trade_date")
            .reset_index(drop=True)
        )


class EastmoneyKlineFetcher:
    source_id = "eastmoney_kline"

    def __init__(
        self,
        *,
        endpoint: str = DEFAULT_EASTMONEY_KLINE_ENDPOINT,
        timeout: float = 30.0,
    ) -> None:
        self.endpoint = endpoint
        self.timeout = timeout

    def fetch_daily(
        self,
        security_code: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
    ) -> pd.DataFrame:
        secid = to_eastmoney_secid(security_code)
        beg = pd.Timestamp(start).strftime("%Y%m%d")
        end_str = pd.Timestamp(end).strftime("%Y%m%d")
        query = urllib.parse.urlencode(
            {
                "secid": secid,
                "klt": 101,
                "fqt": 1,
                "beg": beg,
                "end": end_str,
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
            }
        )
        url = self.endpoint + "?" + query
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            payload = json.load(response)
        klines = (payload.get("data") or {}).get("klines") or []
        if not klines:
            raise RuntimeError(f"Eastmoney returned no kline rows for {security_code}")
        parsed = [parts[:7] for item in klines if len(parts := str(item).split(",")) >= 7]
        if not parsed:
            raise RuntimeError(f"Eastmoney returned no valid kline rows for {security_code}")
        frame = pd.DataFrame(
            parsed,
            columns=["trade_date", "open", "close", "high", "low", "volume", "amount"],
        )
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        for column in ["open", "close", "high", "low", "volume", "amount"]:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        frame = frame.dropna(subset=["trade_date", "open", "close", "amount"])
        columns = (
            ["trade_date", "open", "close", "high", "low", "volume", "amount"]
            if include_ohlc
            else ["trade_date", "open", "close", "amount"]
        )
        return (
            frame.loc[
                frame["trade_date"].between(pd.Timestamp(start), pd.Timestamp(end)),
                columns,
            ]
            .drop_duplicates("trade_date")
            .sort_values("trade_date")
            .reset_index(drop=True)
        )


class PurchasedExportFetcher:
    source_id = "purchased_export"

    def __init__(self, bundle_root: str | Path) -> None:
        self.bundle_root = Path(bundle_root).expanduser().resolve()

    def fetch_daily(
        self,
        security_code: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
    ) -> pd.DataFrame:
        parquet_path = self.bundle_root / "etf_market_daily.parquet"
        if not parquet_path.is_file():
            raise FileNotFoundError(f"purchased export parquet missing: {parquet_path}")
        frame = pd.read_parquet(parquet_path)
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        subset = frame.loc[
            (frame["security_code"] == security_code)
            & frame["trade_date"].between(pd.Timestamp(start), pd.Timestamp(end))
        ].copy()
        if subset.empty:
            raise RuntimeError(f"purchased export has no rows for {security_code}")
        columns = (
            [
                col
                for col in ["trade_date", "open", "close", "high", "low", "volume", "amount"]
                if col in subset.columns
            ]
            if include_ohlc
            else ["trade_date", "open", "close", "amount"]
        )
        return (
            subset[columns]
            .drop_duplicates("trade_date")
            .sort_values("trade_date")
            .reset_index(drop=True)
        )


class FailoverMarketDataFetcher:
    """Executes primary -> secondary fetchers with exponential backoff retries."""

    def __init__(
        self,
        fetchers: list[MarketDataFetcher] | tuple[MarketDataFetcher, ...],
        *,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        max_jump_pct: float = 0.25,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not fetchers:
            raise ValueError("FailoverMarketDataFetcher requires at least one fetcher")
        self.fetchers = tuple(fetchers)
        self.max_retries = max(1, int(max_retries))
        self.backoff_base = float(backoff_base)
        self.max_jump_pct = float(max_jump_pct)
        self.sleep_fn = sleep_fn

    def fetch_daily(
        self,
        security_code: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
        prev_close: float | None = None,
    ) -> FetchResult:
        errors: list[str] = []
        total_retries = 0
        for idx, fetcher in enumerate(self.fetchers):
            for attempt in range(self.max_retries):
                try:
                    frame = fetcher.fetch_daily(
                        security_code, start, end, include_ohlc=include_ohlc
                    )
                    if frame.empty:
                        raise RuntimeError(f"{fetcher.source_id} returned empty frame")
                    warnings = validate_price_continuity(
                        prev_close, frame, max_jump_pct=self.max_jump_pct
                    )
                    return FetchResult(
                        security_code=security_code,
                        frame=frame,
                        source_id=fetcher.source_id,
                        retries=total_retries,
                        failover_used=idx > 0,
                        warnings=tuple(warnings),
                    )
                except Exception as exc:
                    errors.append(f"{fetcher.source_id}[try={attempt + 1}]: {exc}")
                    if attempt + 1 < self.max_retries:
                        total_retries += 1
                        delay = self.backoff_base * (2**attempt)
                        if delay > 0:
                            self.sleep_fn(delay)
        raise RuntimeError(
            f"all market data sources failed for {security_code}: " + "; ".join(errors)
        )
