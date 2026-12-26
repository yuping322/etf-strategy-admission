"""Market data source adapters/fetchers (Tencent, Eastmoney, purchased export)."""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pandas as pd

from ...core.io import _reject_json_constant
from ...core.parsing import normalize_trade_date
from .base import AdjustMode, to_eastmoney_secid, to_tencent_symbol
from .eastmoney_parser import (
    _EASTMONEY_FQT,
    DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT,
    parse_eastmoney_corporate_actions_html,
    parse_eastmoney_kline_rows,
)

DEFAULT_TENCENT_ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
DEFAULT_EASTMONEY_KLINE_ENDPOINT = "https://push2delay.eastmoney.com/api/qt/stock/kline/get"
EASTMONEY_KLINE_ENDPOINT_FALLBACKS = (
    "https://push2delay.eastmoney.com/api/qt/stock/kline/get",
    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://92.push2his.eastmoney.com/api/qt/stock/kline/get",
)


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
        adjust: AdjustMode = "qfq",
    ) -> pd.DataFrame:
        if adjust not in {"none", "qfq", "hfq"}:
            raise ValueError(f"unsupported adjust mode: {adjust}")
        symbol = to_tencent_symbol(security_code)
        rows: list[list[object]] = []
        cursor = pd.Timestamp(end)
        first = pd.Timestamp(start)
        while cursor >= first:
            if adjust == "none":
                param = f"{symbol},day,{first.date()},{cursor.date()},500,bfq"
            else:
                param = f"{symbol},day,{first.date()},{cursor.date()},500,{adjust}"
            url = self.endpoint + "?" + urllib.parse.urlencode({"param": param})
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.load(response, parse_constant=_reject_json_constant)
            data = payload.get("data", {}).get(symbol, {})
            if adjust == "none":
                page = data.get("day") or []
            elif adjust == "hfq":
                hfq_page = data.get("hfqday")
                if hfq_page:
                    page = hfq_page
                elif data.get("qfqday"):
                    # Prefer forward-adjusted bars over silent unadjusted fallback.
                    raise RuntimeError(
                        f"Tencent missing hfqday for {security_code} while qfqday exists; "
                        "refusing silent fallback to unadjusted day"
                    )
                else:
                    # Some never-distributed ETFs only expose unadjusted `day`.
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
            next_cursor = oldest - pd.Timedelta(1, unit="D")
            if oldest <= first or len(page) < 500 or next_cursor >= cursor:
                break
            cursor = next_cursor
            if self.pause > 0:
                time.sleep(self.pause)
        if not rows:
            raise RuntimeError(f"Tencent returned no daily rows for {security_code}")
        frame = pd.DataFrame(rows, columns=["trade_date", "open", "close", "high", "low", "volume"])
        frame["trade_date"] = normalize_trade_date(frame["trade_date"])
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
        endpoint_fallbacks: tuple[str, ...] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.timeout = timeout
        fallbacks = (
            endpoint_fallbacks
            if endpoint_fallbacks is not None
            else EASTMONEY_KLINE_ENDPOINT_FALLBACKS
        )
        ordered = [endpoint, *[item for item in fallbacks if item != endpoint]]
        self._endpoints = tuple(dict.fromkeys(ordered))

    def fetch_daily(
        self,
        security_code: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
        adjust: AdjustMode = "qfq",
    ) -> pd.DataFrame:
        if adjust not in _EASTMONEY_FQT:
            raise ValueError(f"unsupported adjust mode: {adjust}")
        secid = to_eastmoney_secid(security_code)
        beg = pd.Timestamp(start).strftime("%Y%m%d")
        end_str = pd.Timestamp(end).strftime("%Y%m%d")
        query = urllib.parse.urlencode(
            {
                "secid": secid,
                "klt": 101,
                "fqt": _EASTMONEY_FQT[adjust],
                "beg": beg,
                "end": end_str,
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
            }
        )
        errors: list[str] = []
        klines: list[object] = []
        for endpoint in self._endpoints:
            url = endpoint + "?" + query
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://quote.eastmoney.com/",
                    "Accept": "*/*",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    loaded = json.load(response, parse_constant=_reject_json_constant)
                if not isinstance(loaded, dict):
                    raise RuntimeError("eastmoney payload is not an object")
                data_obj = loaded.get("data")
                if not isinstance(data_obj, dict):
                    raise RuntimeError("eastmoney payload missing data object")
                raw_klines = data_obj.get("klines")
                if not isinstance(raw_klines, list) or not raw_klines:
                    raise RuntimeError("eastmoney payload returned empty klines")
                klines = raw_klines
                break
            except Exception as exc:
                errors.append(f"{endpoint}: {exc}")
        if not klines:
            raise RuntimeError(
                f"Eastmoney kline fetch failed for {security_code}: " + "; ".join(errors)
            )
        return parse_eastmoney_kline_rows(
            klines, security_code, start, end, include_ohlc=include_ohlc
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
        adjust: AdjustMode = "qfq",
    ) -> pd.DataFrame:
        if adjust not in {"none", "qfq", "hfq"}:
            raise ValueError(f"unsupported adjust mode: {adjust}")
        parquet_path = self.bundle_root / "etf_market_daily.parquet"
        if not parquet_path.is_file():
            raise FileNotFoundError(f"purchased export parquet missing: {parquet_path}")
        frame = pd.read_parquet(parquet_path)
        frame["trade_date"] = normalize_trade_date(frame["trade_date"])
        subset = (
            frame.loc[
                (frame["security_code"] == security_code)
                & frame["trade_date"].between(pd.Timestamp(start), pd.Timestamp(end))
            ]
            .drop_duplicates("trade_date")
            .sort_values("trade_date")
            .reset_index(drop=True)
            .copy()
        )
        if subset.empty:
            raise RuntimeError(f"purchased export has no rows for {security_code}")
        has_adj = "adj_factor" in subset.columns
        if adjust == "none":
            if not has_adj:
                raise ValueError(
                    f"purchased export missing adj_factor required for adjust='none' "
                    f"({security_code})"
                )
        elif adjust == "hfq":
            if not has_adj:
                raise ValueError(
                    f"purchased export missing adj_factor required for adjust='hfq' "
                    f"({security_code})"
                )
            factor = pd.to_numeric(subset["adj_factor"], errors="coerce")
            if factor.isna().any() or (factor <= 0).any():
                raise ValueError(
                    f"purchased export contains invalid adj_factor for {security_code}"
                )
            for col in ("open", "close", "high", "low"):
                if col in subset.columns:
                    subset[col] = pd.to_numeric(subset[col], errors="coerce") * factor
        elif adjust == "qfq" and has_adj:
            factor = pd.to_numeric(subset["adj_factor"], errors="coerce")
            if factor.isna().any() or (factor <= 0).any():
                raise ValueError(
                    f"purchased export contains invalid adj_factor for {security_code}"
                )
            latest_factor = float(factor.iloc[-1])
            qfq_scale = factor / latest_factor
            for col in ("open", "close", "high", "low"):
                if col in subset.columns:
                    subset[col] = pd.to_numeric(subset[col], errors="coerce") * qfq_scale
        columns = (
            [
                col
                for col in [
                    "trade_date",
                    "open",
                    "close",
                    "high",
                    "low",
                    "volume",
                    "amount",
                    "adj_factor",
                ]
                if col in subset.columns
            ]
            if include_ohlc
            else [
                col
                for col in ["trade_date", "open", "close", "amount", "adj_factor"]
                if col in subset.columns
            ]
        )
        return (
            subset[columns]
            .drop_duplicates("trade_date")
            .sort_values("trade_date")
            .reset_index(drop=True)
        )


def fetch_corporate_actions(
    security_code: str,
    start: str,
    end: str,
    *,
    endpoint: str = DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT,
    timeout: float = 20.0,
    known_at: str | None = None,
) -> pd.DataFrame:
    """Fetch authoritative dividend and split records from Eastmoney (zero-credential HTTPS)."""
    bare_code = security_code.strip().upper().split(".")[0]
    url = endpoint.format(code=bare_code)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://fundf10.eastmoney.com/",
        },
    )
    html: str | None = None
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
            break
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    if html is None:
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"corporate actions fetch failed: {security_code}")
    return parse_eastmoney_corporate_actions_html(
        html, security_code.strip().upper(), start, end, known_at=known_at
    )


__all__ = [
    "DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT",
    "DEFAULT_EASTMONEY_KLINE_ENDPOINT",
    "DEFAULT_TENCENT_ENDPOINT",
    "EASTMONEY_KLINE_ENDPOINT_FALLBACKS",
    "EastmoneyKlineFetcher",
    "PurchasedExportFetcher",
    "TencentFqklineFetcher",
    "_EASTMONEY_FQT",
    "fetch_corporate_actions",
]
