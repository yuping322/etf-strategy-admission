"""Primary/secondary ETF market data fetchers with exponential-backoff failover (F-03 / WP2)."""

from __future__ import annotations

import inspect
import json
import logging
import math
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pandas as pd

from .base import (
    AdjustMode,
    FetchResult,
    MarketDataFetcher,
    to_eastmoney_secid,
    to_tencent_symbol,
    validate_price_continuity,
)

DEFAULT_TENCENT_ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
DEFAULT_EASTMONEY_KLINE_ENDPOINT = "https://push2delay.eastmoney.com/api/qt/stock/kline/get"
EASTMONEY_KLINE_ENDPOINT_FALLBACKS = (
    "https://push2delay.eastmoney.com/api/qt/stock/kline/get",
    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://92.push2his.eastmoney.com/api/qt/stock/kline/get",
)

_EASTMONEY_FQT = {"none": 0, "qfq": 1, "hfq": 2}
logger = logging.getLogger(__name__)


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
                payload = json.load(response)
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
                    loaded = json.load(response)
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
        adjust: AdjustMode = "qfq",
    ) -> pd.DataFrame:
        if adjust not in {"none", "qfq", "hfq"}:
            raise ValueError(f"unsupported adjust mode: {adjust}")
        parquet_path = self.bundle_root / "etf_market_daily.parquet"
        if not parquet_path.is_file():
            raise FileNotFoundError(f"purchased export parquet missing: {parquet_path}")
        frame = pd.read_parquet(parquet_path)
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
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


def _call_fetcher_daily(
    fetcher: MarketDataFetcher,
    security_code: str,
    start: str,
    end: str,
    *,
    include_ohlc: bool,
    adjust: AdjustMode,
) -> pd.DataFrame:
    sig = inspect.signature(fetcher.fetch_daily)
    if "adjust" in sig.parameters:
        return fetcher.fetch_daily(
            security_code, start, end, include_ohlc=include_ohlc, adjust=adjust
        )
    return fetcher.fetch_daily(security_code, start, end, include_ohlc=include_ohlc)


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
        adjust: AdjustMode = "qfq",
    ) -> FetchResult:
        errors: list[str] = []
        total_retries = 0
        for idx, fetcher in enumerate(self.fetchers):
            for attempt in range(self.max_retries):
                try:
                    frame = _call_fetcher_daily(
                        fetcher,
                        security_code,
                        start,
                        end,
                        include_ohlc=include_ohlc,
                        adjust=adjust,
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


def anchor_adj_factor(
    prev_frame: pd.DataFrame | None,
    new_frame: pd.DataFrame,
    *,
    strict: bool = False,
) -> pd.DataFrame:
    """Align new_frame adj_factor onto prev_frame scale via earliest overlap date."""
    if (
        prev_frame is None
        or prev_frame.empty
        or new_frame.empty
        or "adj_factor" not in prev_frame.columns
        or "adj_factor" not in new_frame.columns
        or "trade_date" not in prev_frame.columns
        or "trade_date" not in new_frame.columns
    ):
        return new_frame
    prev_dates = pd.to_datetime(prev_frame["trade_date"], errors="coerce").dt.normalize()
    new_dates = pd.to_datetime(new_frame["trade_date"], errors="coerce").dt.normalize()
    prev_map = dict(
        zip(
            prev_dates,
            pd.to_numeric(prev_frame["adj_factor"], errors="coerce"),
            strict=False,
        )
    )
    new_map = dict(
        zip(
            new_dates,
            pd.to_numeric(new_frame["adj_factor"], errors="coerce"),
            strict=False,
        )
    )
    common = sorted(
        d
        for d in set(prev_map).intersection(new_map)
        if pd.notna(d)
        and pd.notna(prev_map[d])
        and pd.notna(new_map[d])
        and math.isfinite(float(prev_map[d]))
        and math.isfinite(float(new_map[d]))
        and float(prev_map[d]) > 0
        and float(new_map[d]) > 0
    )
    if not common:
        if strict:
            raise ValueError(
                "anchor_adj_factor_no_overlap: no overlapping positive adj_factor dates between "
                f"prev_frame ({prev_dates.min()}..{prev_dates.max()}) and "
                f"new_frame ({new_dates.min()}..{new_dates.max()})"
            )
        logger.warning(
            "anchor_adj_factor: no overlapping positive adj_factor dates between prev_frame "
            "(%s..%s) and new_frame (%s..%s); returning unanchored adj_factor",
            prev_dates.min(),
            prev_dates.max(),
            new_dates.min(),
            new_dates.max(),
        )
        return new_frame
    anchor_date = common[0]
    scale = float(prev_map[anchor_date]) / float(new_map[anchor_date])
    if not math.isfinite(scale) or scale <= 0:
        if strict:
            raise ValueError(
                f"anchor_adj_factor_invalid_scale: non-finite or non-positive scale {scale}"
            )
        return new_frame
    if abs(scale - 1.0) <= 1e-12:
        return new_frame
    aligned = new_frame.copy()
    aligned["adj_factor"] = (pd.to_numeric(aligned["adj_factor"], errors="coerce") * scale).round(
        10
    )
    return aligned


def fetch_dual_basis_daily(
    failover: FailoverMarketDataFetcher,
    security_code: str,
    start: str,
    end: str,
    *,
    include_ohlc: bool = False,
    prev_close: float | None = None,
    prev_frame: pd.DataFrame | None = None,
    use_multiplicative_adj: bool = False,
    corporate_actions: pd.DataFrame | None = None,
    strict_anchor: bool = False,
) -> FetchResult:
    """Fetch raw unadjusted OHLCV plus back-adjusted factor from the SAME source atomically.

    Fetching raw and hfq from the same provider prevents cross-provider base-factor
    mismatches from fabricating spurious dividend/split events.
    """
    if use_multiplicative_adj and corporate_actions is None:
        raise ValueError(
            "use_multiplicative_adj requires explicit corporate_actions to avoid "
            "additive-HFQ dividend hallucination"
        )
    errors: list[str] = []
    total_retries = 0
    for idx, fetcher in enumerate(failover.fetchers):
        for attempt in range(failover.max_retries):
            try:
                raw_df = _call_fetcher_daily(
                    fetcher,
                    security_code,
                    start,
                    end,
                    include_ohlc=include_ohlc,
                    adjust="none",
                )
                if raw_df.empty:
                    raise RuntimeError(f"{fetcher.source_id} returned empty raw frame")
                hfq_df = _call_fetcher_daily(
                    fetcher,
                    security_code,
                    start,
                    end,
                    include_ohlc=False,
                    adjust="hfq",
                )
                if hfq_df.empty:
                    raise RuntimeError(f"{fetcher.source_id} returned empty hfq frame")
                raw_part = raw_df.copy()
                raw_part["trade_date"] = pd.to_datetime(raw_part["trade_date"]).dt.normalize()
                hfq_part = hfq_df[["trade_date", "close"]].copy()
                hfq_part["trade_date"] = pd.to_datetime(hfq_part["trade_date"]).dt.normalize()
                hfq_part = hfq_part.drop_duplicates(subset=["trade_date"], keep="last").rename(
                    columns={"close": "_close_hfq"}
                )
                merged = raw_part.merge(hfq_part, on="trade_date", how="left")
                close_raw = pd.to_numeric(merged["close"], errors="coerce")
                close_hfq = pd.to_numeric(merged["_close_hfq"], errors="coerce")
                finite_raw = close_raw.map(lambda v: v == v and abs(v) != float("inf"))
                finite_hfq = close_hfq.map(lambda v: v == v and abs(v) != float("inf"))
                valid = close_raw.gt(0) & close_hfq.gt(0) & finite_raw & finite_hfq
                if not valid.all():
                    raise RuntimeError(
                        f"{fetcher.source_id} failed to align positive raw/hfq closes "
                        f"for {security_code}"
                    )
                merged["adj_factor"] = (close_hfq / close_raw).round(10)
                merged = merged.drop(columns=["_close_hfq"])
                if use_multiplicative_adj:
                    had_sec_col = "security_code" in merged.columns
                    work_df = merged.copy()
                    if not had_sec_col:
                        work_df["security_code"] = security_code
                    work_df = compute_multiplicative_adj_factor(work_df, corporate_actions)
                    if not had_sec_col:
                        work_df = work_df.drop(columns=["security_code"])
                    merged = work_df
                if prev_frame is not None and not prev_frame.empty:
                    merged = anchor_adj_factor(prev_frame, merged, strict=strict_anchor)
                warnings = validate_price_continuity(
                    prev_close, merged, max_jump_pct=failover.max_jump_pct
                )
                warnings.extend(validate_adjusted_return_bounds(merged))
                return FetchResult(
                    security_code=security_code,
                    frame=merged,
                    source_id=fetcher.source_id,
                    retries=total_retries,
                    failover_used=idx > 0,
                    warnings=tuple(warnings),
                )
            except ValueError as exc:
                if str(exc).startswith("anchor_adj_factor_"):
                    raise
                errors.append(f"{fetcher.source_id}[try={attempt + 1}]: {exc}")
                if attempt + 1 < failover.max_retries:
                    total_retries += 1
                    delay = failover.backoff_base * (2**attempt)
                    if delay > 0:
                        failover.sleep_fn(delay)
            except Exception as exc:
                errors.append(f"{fetcher.source_id}[try={attempt + 1}]: {exc}")
                if attempt + 1 < failover.max_retries:
                    total_retries += 1
                    delay = failover.backoff_base * (2**attempt)
                    if delay > 0:
                        failover.sleep_fn(delay)
    raise RuntimeError(
        f"all dual-basis market data sources failed for {security_code}: " + "; ".join(errors)
    )


def derive_corporate_actions_from_adj_factor(
    market_frame: pd.DataFrame,
    *,
    tol: float = 1e-4,
) -> pd.DataFrame:
    """Derive deterministic corporate_actions rows from step changes in adj_factor.

    On an ex-date t where ``ratio = adj_factor[t] / adj_factor[t-1]`` deviates from 1.0:
    - Large discrete jumps (ratio >= 1.5 or ratio <= 0.67, or near-integer/tenth split ratio
      above 1.2) are classified as ``split`` / ``reverse_split``.
    - Moderate positive jumps are classified as ``cash_dividend`` with
      ``cash_per_share = prev_close_raw * (1 - 1 / ratio)``.
    """
    columns = ["ex_date", "security_code", "action_type", "cash_per_share", "split_ratio"]
    if market_frame.empty or "adj_factor" not in market_frame.columns:
        return pd.DataFrame(columns=columns)
    ordered = market_frame.copy()
    ordered["trade_date"] = pd.to_datetime(ordered["trade_date"])
    ordered = ordered.sort_values(["security_code", "trade_date"]).reset_index(drop=True)
    rows: list[dict[str, object]] = []
    for code, grp in ordered.groupby("security_code", sort=True):
        factors = pd.to_numeric(grp["adj_factor"], errors="coerce").to_list()
        closes = pd.to_numeric(grp["close"], errors="coerce").to_list()
        dates = grp["trade_date"].to_list()
        for idx in range(1, len(dates)):
            prev_f = factors[idx - 1]
            curr_f = factors[idx]
            prev_c = closes[idx - 1]
            if not math.isfinite(prev_f) or not math.isfinite(curr_f) or prev_f <= 0 or curr_f <= 0:
                continue
            ratio = curr_f / prev_f
            if abs(ratio - 1.0) <= tol:
                continue
            ex_date = pd.Timestamp(dates[idx]).normalize()
            if ratio <= 0.67:
                rows.append(
                    {
                        "ex_date": ex_date,
                        "security_code": str(code),
                        "action_type": "reverse_split",
                        "cash_per_share": 0.0,
                        "split_ratio": round(ratio, 6),
                    }
                )
            elif ratio >= 1.5 or (ratio > 1.2 and abs(ratio - round(ratio, 1)) < 0.02):
                rows.append(
                    {
                        "ex_date": ex_date,
                        "security_code": str(code),
                        "action_type": "split",
                        "cash_per_share": 0.0,
                        "split_ratio": round(ratio, 6),
                    }
                )
            elif (ratio - 1.0) >= max(tol, 0.001) and math.isfinite(prev_c) and prev_c > 0:
                cash_per_share = prev_c * (1.0 - 1.0 / ratio)
                if cash_per_share >= 0.001:
                    rows.append(
                        {
                            "ex_date": ex_date,
                            "security_code": str(code),
                            "action_type": "cash_dividend",
                            "cash_per_share": round(cash_per_share, 6),
                            "split_ratio": 1.0,
                        }
                    )
    if not rows:
        return pd.DataFrame(columns=columns)
    return pd.DataFrame(rows, columns=columns)


def compute_multiplicative_adj_factor(
    market_frame: pd.DataFrame,
    corporate_actions: pd.DataFrame | None,
) -> pd.DataFrame:
    """Recompute exact piecewise-constant multiplicative adj_factor from corporate_actions.

    Avoids the daily return compression caused by additive hfq feeds
    (where ``hfq = split * raw + cum_div`` makes ``hfq / raw`` oscillate daily).
    """
    if market_frame.empty:
        return market_frame.copy()
    out = market_frame.copy()
    out["trade_date"] = pd.to_datetime(out["trade_date"]).dt.normalize()
    code_col = "security_code" if "security_code" in out.columns else "code"
    out = out.sort_values([code_col, "trade_date"]).reset_index(drop=True)

    ca_by_code: dict[str, list[tuple[pd.Timestamp, str, float, float]]] = {}
    if corporate_actions is not None and not corporate_actions.empty:
        ca = corporate_actions.copy()
        ca["ex_date"] = pd.to_datetime(ca["ex_date"], errors="coerce").dt.normalize()
        ca_code_col = "security_code" if "security_code" in ca.columns else "code"
        if ca_code_col in ca.columns:
            for r in ca.itertuples(index=False):
                ex_dt = getattr(r, "ex_date", pd.NaT)
                if pd.isna(ex_dt):
                    continue
                norm_code = str(getattr(r, ca_code_col)).strip().upper()
                if not norm_code:
                    continue
                ca_by_code.setdefault(norm_code, []).append(
                    (
                        pd.Timestamp(ex_dt).normalize(),
                        str(getattr(r, "action_type", "")).strip().lower(),
                        float(getattr(r, "cash_per_share", 0.0) or 0.0),
                        float(getattr(r, "split_ratio", 1.0) or 1.0),
                    )
                )
            for events in ca_by_code.values():
                events.sort(key=lambda item: item[0])

    new_factors = [1.0] * len(out)
    for code, grp in out.groupby(code_col, sort=False):
        norm_code = str(code).strip().upper()
        code_events = ca_by_code.get(norm_code, [])
        idxs = grp.index.to_list()
        dates = grp["trade_date"].to_list()
        closes = pd.to_numeric(grp["close"], errors="coerce").to_list()
        factor = 1.0
        for pos, row_idx in enumerate(idxs):
            if pos == 0:
                matched_events = [ev for ev in code_events if ev[0] == dates[0]]
                for _, atype, _cash_ps, split_ratio in matched_events:
                    if (
                        atype in {"split", "reverse_split"}
                        and math.isfinite(split_ratio)
                        and split_ratio > 0
                    ):
                        factor *= split_ratio
            else:
                prev_date = dates[pos - 1]
                curr_date = dates[pos]
                prev_c = closes[pos - 1]
                matched_events = [
                    ev for ev in code_events if prev_date < ev[0] <= curr_date
                ]
                for _, atype, cash_ps, split_ratio in matched_events:
                    if (
                        atype in {"split", "reverse_split"}
                        and math.isfinite(split_ratio)
                        and split_ratio > 0
                    ):
                        factor *= split_ratio
                    elif (
                        atype == "cash_dividend"
                        and math.isfinite(cash_ps)
                        and math.isfinite(prev_c)
                        and 0.0 < cash_ps < prev_c
                    ):
                        factor *= prev_c / (prev_c - cash_ps)
            new_factors[row_idx] = round(factor, 10)
    out["adj_factor"] = new_factors
    return out


DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT = "https://fundf10.eastmoney.com/fhsp_{code}.html"
CORPORATE_ACTION_COLUMNS = [
    "ex_date",
    "security_code",
    "action_type",
    "cash_per_share",
    "split_ratio",
    "source",
    "known_at",
]


def parse_eastmoney_corporate_actions_html(
    html: str,
    security_code: str,
    start: str,
    end: str,
    *,
    known_at: str | None = None,
) -> pd.DataFrame:
    """Parse Eastmoney fund dividend & split HTML tables into corporate_actions/1.0."""
    start_ts = pd.Timestamp(start)
    end_ts = pd.Timestamp(end)
    capture_ts = known_at or pd.Timestamp.now(tz="Asia/Shanghai").isoformat()
    rows: list[dict[str, object]] = []
    if not isinstance(html, str) or not html.strip():
        raise ValueError(f"Eastmoney corporate actions HTML is empty for {security_code}")

    tables = re.findall(r"<table[^>]*>.*?</table>", html, flags=re.IGNORECASE | re.DOTALL)
    matched_tables = 0
    for table in tables:
        tr_list = re.findall(r"<tr[^>]*>(.*?)</tr>", table, flags=re.IGNORECASE | re.DOTALL)
        if not tr_list:
            continue
        headers = [
            re.sub(r"<[^>]+>", "", cell).strip()
            for cell in re.findall(
                r"<t[hd][^>]*>(.*?)</t[hd]>", tr_list[0], flags=re.IGNORECASE | re.DOTALL
            )
        ]
        header_text = " ".join(headers)
        is_dividend = ("除息日" in header_text) and (
            "每份分红" in header_text or "分红" in header_text
        )
        is_split = ("拆分折算日" in header_text or "拆分日" in header_text) and (
            "拆分折算比例" in header_text or "拆分比例" in header_text
        )
        if not (is_dividend or is_split):
            continue
        matched_tables += 1
        for tr in tr_list[1:]:
            cells = [
                re.sub(r"<[^>]+>", "", cell).strip()
                for cell in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.IGNORECASE | re.DOTALL)
            ]
            if len(cells) < 3:
                continue
            if is_dividend:
                ex_date_idx = next((i for i, h in enumerate(headers) if "除息日" in h), 2)
                amt_idx = next((i for i, h in enumerate(headers) if "分红" in h), 3)
                if ex_date_idx >= len(cells) or amt_idx >= len(cells):
                    continue
                ex_dt = pd.to_datetime(cells[ex_date_idx], errors="coerce")
                amt_cell = cells[amt_idx]
                amt_header = headers[amt_idx] if amt_idx < len(headers) else ""
                m_per_n = re.search(
                    r"每\s*([0-9]+(?:\.[0-9]+)?)\s*份[^0-9]*([0-9]+(?:\.[0-9]+)?)",
                    amt_cell,
                )
                m_per_one = re.search(
                    r"每份[^0-9]*([0-9]+(?:\.[0-9]+)?)",
                    amt_cell,
                )
                if m_per_n:
                    unit = float(m_per_n.group(1))
                    cash_val = float(m_per_n.group(2)) / unit if unit > 0 else 0.0
                elif m_per_one:
                    cash_val = float(m_per_one.group(1))
                else:
                    m_amt = re.search(r"([0-9]+(?:\.[0-9]+)?)", amt_cell)
                    if not m_amt:
                        continue
                    m_hdr_unit = re.search(r"每\s*([0-9]+(?:\.[0-9]+)?)\s*份", amt_header)
                    hdr_unit = float(m_hdr_unit.group(1)) if m_hdr_unit else 1.0
                    cash_val = float(m_amt.group(1)) / hdr_unit if hdr_unit > 0 else 0.0
                if pd.isna(ex_dt) or cash_val <= 0 or ex_dt < start_ts or ex_dt > end_ts:
                    continue
                rows.append(
                    {
                        "ex_date": pd.Timestamp(ex_dt).normalize(),
                        "security_code": security_code,
                        "action_type": "cash_dividend",
                        "cash_per_share": round(cash_val, 6),
                        "split_ratio": 1.0,
                        "source": "eastmoney_corporate_actions",
                        "known_at": capture_ts,
                    }
                )
            elif is_split:
                ex_date_idx = next(
                    (i for i, h in enumerate(headers) if "拆分" in h and "日" in h), 1
                )
                ratio_idx = next((i for i, h in enumerate(headers) if "比例" in h), 3)
                if ex_date_idx >= len(cells) or ratio_idx >= len(cells):
                    continue
                ex_dt = pd.to_datetime(cells[ex_date_idx], errors="coerce")
                ratio_cell = cells[ratio_idx]
                m_colon = re.search(
                    r"([0-9]+(?:\.[0-9]+)?)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)",
                    ratio_cell,
                )
                if m_colon is not None:
                    lhs = float(m_colon.group(1))
                    rhs = float(m_colon.group(2))
                    if lhs <= 0 or rhs <= 0:
                        continue
                    ratio_val = rhs / lhs
                else:
                    m_num = re.search(r"([0-9]+(?:\.[0-9]+)?)", ratio_cell)
                    if m_num is None:
                        continue
                    ratio_val = float(m_num.group(1))
                if pd.isna(ex_dt):
                    continue
                if ratio_val <= 0 or abs(ratio_val - 1.0) <= 1e-6:
                    continue
                if ex_dt < start_ts or ex_dt > end_ts:
                    continue
                rows.append(
                    {
                        "ex_date": pd.Timestamp(ex_dt).normalize(),
                        "security_code": security_code,
                        "action_type": "split" if ratio_val > 1.0 else "reverse_split",
                        "cash_per_share": 0.0,
                        "split_ratio": round(ratio_val, 6),
                        "source": "eastmoney_corporate_actions",
                        "known_at": capture_ts,
                    }
                )

    if matched_tables == 0:
        raise ValueError(
            f"Eastmoney corporate actions HTML missing expected dividend/split table structure "
            f"for {security_code}"
        )
    if not rows:
        return pd.DataFrame(columns=CORPORATE_ACTION_COLUMNS)
    frame = pd.DataFrame(rows, columns=CORPORATE_ACTION_COLUMNS)
    return (
        frame.drop_duplicates(subset=["ex_date", "security_code", "action_type"], keep="last")
        .sort_values(["security_code", "ex_date"])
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


def resolve_corporate_actions_per_symbol(
    target_codes: list[str] | tuple[str, ...],
    market_frame: pd.DataFrame,
    *,
    start: str,
    end: str,
    start_by_code: dict[str, str] | None = None,
    fetcher: Callable[[str, str, str], pd.DataFrame] | None = None,
    known_at: str | None = None,
) -> tuple[pd.DataFrame, dict[str, str]]:
    """Fetch corporate actions per symbol with independent per-symbol fallback on failure.

    Each security is fetched independently so a failure on one symbol never drops
    or corrupts other symbols, and only the failed symbol falls back to
    ``derive_corporate_actions_from_adj_factor`` for its own market rows.
    """
    capture_ts = known_at or pd.Timestamp.now(tz="Asia/Shanghai").isoformat()
    frames: list[pd.DataFrame] = []
    errors: dict[str, str] = {}
    ordered_codes = sorted(
        {str(code).strip().upper() for code in target_codes if str(code).strip()}
    )
    has_code_col = not market_frame.empty and "security_code" in market_frame.columns

    for code in ordered_codes:
        code_start = (start_by_code or {}).get(code, start)
        if fetcher is None:
            if has_code_col:
                sub = market_frame.loc[
                    market_frame["security_code"].astype(str).str.strip().str.upper().eq(code)
                ]
                derived = derive_corporate_actions_from_adj_factor(sub)
                if not derived.empty:
                    derived = derived.copy()
                    derived["source"] = "derived_from_adj_factor"
                    derived["known_at"] = capture_ts
                    frames.append(derived[CORPORATE_ACTION_COLUMNS])
            continue
        try:
            part = fetcher(code, code_start, end)
            if part is not None and not part.empty:
                normalized = part.copy()
                if "source" not in normalized.columns:
                    normalized["source"] = "eastmoney_corporate_actions"
                if "known_at" not in normalized.columns:
                    normalized["known_at"] = capture_ts
                frames.append(normalized[CORPORATE_ACTION_COLUMNS])
        except Exception as exc:
            errors[code] = f"{type(exc).__name__}: {exc}"[:500]
            if has_code_col:
                sub = market_frame.loc[
                    market_frame["security_code"].astype(str).str.strip().str.upper().eq(code)
                ]
                derived = derive_corporate_actions_from_adj_factor(sub)
                if not derived.empty:
                    derived = derived.copy()
                    derived["source"] = "derived_from_adj_factor"
                    derived["known_at"] = capture_ts
                    frames.append(derived[CORPORATE_ACTION_COLUMNS])

    if not frames:
        return pd.DataFrame(columns=CORPORATE_ACTION_COLUMNS), errors
    combined = pd.concat(frames, ignore_index=True)
    combined["ex_date"] = pd.to_datetime(combined["ex_date"]).dt.normalize()
    combined = (
        combined.drop_duplicates(subset=["ex_date", "security_code", "action_type"], keep="last")
        .sort_values(["ex_date", "security_code", "action_type"])
        .reset_index(drop=True)
    )
    return combined, errors


def align_corporate_actions_ex_dates(
    corporate_actions_frame: pd.DataFrame,
    market_frame: pd.DataFrame,
    *,
    max_forward_trading_days: int = 5,
    split_rel_tol: float = 0.05,
    dividend_min_jump: float = 0.001,
) -> pd.DataFrame:
    """Align record/conversion dates (e.g. Eastmoney 拆分折算日 or MMF dividend record date)
    to the exact exchange trading day when raw prices and adj_factor jump.

    China ETF split announcements report the conversion record date (T), while the
    exchange re-prices shares on the next active trading day (T+1, after any split
    suspension). Applying shares *= split_ratio on T while valuing at pre-split close
    creates a 1-day phantom NAV spike; aligning ex_date to the observed adj_factor jump
    eliminates that mismatch while preserving authoritative cash/ratio values.
    """
    if (
        corporate_actions_frame.empty
        or market_frame.empty
        or "adj_factor" not in market_frame.columns
        or not {"ex_date", "security_code", "action_type"}.issubset(corporate_actions_frame.columns)
    ):
        return corporate_actions_frame

    ordered_mkt = market_frame.copy()
    ordered_mkt["trade_date"] = pd.to_datetime(ordered_mkt["trade_date"]).dt.normalize()
    ordered_mkt = ordered_mkt.sort_values(["security_code", "trade_date"]).reset_index(drop=True)

    code_jumps: dict[str, list[tuple[pd.Timestamp, float]]] = {}
    for code, grp in ordered_mkt.groupby("security_code", sort=False):
        dates = grp["trade_date"].to_list()
        factors = pd.to_numeric(grp["adj_factor"], errors="coerce").to_list()
        ratios: list[tuple[pd.Timestamp, float]] = []
        for idx in range(1, len(dates)):
            prev_f = factors[idx - 1]
            curr_f = factors[idx]
            if math.isfinite(prev_f) and math.isfinite(curr_f) and prev_f > 0 and curr_f > 0:
                ratios.append((pd.Timestamp(dates[idx]).normalize(), curr_f / prev_f))
        code_jumps[str(code).strip().upper()] = ratios

    aligned = corporate_actions_frame.copy()
    aligned["ex_date"] = pd.to_datetime(aligned["ex_date"]).dt.normalize()

    def _matches(action_type: str, split_ratio: float, jump_ratio: float) -> bool:
        if action_type in {"split", "reverse_split"}:
            return abs(jump_ratio - split_ratio) / max(split_ratio, 1e-6) <= split_rel_tol
        if action_type == "cash_dividend":
            return jump_ratio >= 1.0 + dividend_min_jump
        return False

    new_dates: list[pd.Timestamp] = []
    for row in aligned.itertuples(index=False):
        ex_dt = pd.Timestamp(getattr(row, "ex_date")).normalize()
        code = str(getattr(row, "security_code")).strip().upper()
        action_type = str(getattr(row, "action_type"))
        split_ratio = float(getattr(row, "split_ratio", 1.0) or 1.0)
        series = code_jumps.get(code, [])
        if not series:
            new_dates.append(ex_dt)
            continue
        # Check if ex_dt itself already matches the observed adj_factor jump.
        exact_match = any(d == ex_dt and _matches(action_type, split_ratio, r) for d, r in series)
        if exact_match:
            new_dates.append(ex_dt)
            continue
        # Otherwise check the next few trading days strictly after ex_dt.
        after = [(d, r) for d, r in series if d > ex_dt][:max_forward_trading_days]
        matched_dt = next(
            (d for d, r in after if _matches(action_type, split_ratio, r)),
            ex_dt,
        )
        new_dates.append(matched_dt)

    aligned["ex_date"] = new_dates
    return (
        aligned.drop_duplicates(subset=["ex_date", "security_code", "action_type"], keep="last")
        .sort_values(["ex_date", "security_code", "action_type"])
        .reset_index(drop=True)
    )


def check_unexplained_adj_factor_jumps(
    market_frame: pd.DataFrame,
    corporate_actions_frame: pd.DataFrame | None,
    *,
    tol: float = 1e-4,
) -> list[str]:
    """Return warning strings whenever adj_factor jumps without a matching corporate_actions row."""
    if market_frame.empty or "adj_factor" not in market_frame.columns:
        return []
    known_events: set[tuple[str, str]] = set()
    if (
        corporate_actions_frame is not None
        and not corporate_actions_frame.empty
        and {"security_code", "ex_date"}.issubset(corporate_actions_frame.columns)
    ):
        for row in corporate_actions_frame.itertuples(index=False):
            ex_dt = pd.Timestamp(getattr(row, "ex_date")).date().isoformat()
            known_events.add((str(getattr(row, "security_code")).strip().upper(), ex_dt))

    ordered = market_frame.copy()
    ordered["trade_date"] = pd.to_datetime(ordered["trade_date"])
    ordered = ordered.sort_values(["security_code", "trade_date"]).reset_index(drop=True)
    warnings: list[str] = []
    for code, grp in ordered.groupby("security_code", sort=True):
        code_norm = str(code).strip().upper()
        factors = pd.to_numeric(grp["adj_factor"], errors="coerce").to_list()
        dates = grp["trade_date"].to_list()
        for idx in range(1, len(dates)):
            prev_f = factors[idx - 1]
            curr_f = factors[idx]
            if not math.isfinite(prev_f) or not math.isfinite(curr_f) or prev_f <= 0 or curr_f <= 0:
                continue
            ratio = curr_f / prev_f
            if abs(ratio - 1.0) <= tol:
                continue
            ex_str = pd.Timestamp(dates[idx]).date().isoformat()
            if (code_norm, ex_str) not in known_events:
                warnings.append(
                    f"corporate_action_unexplained_adj_jump:{code_norm}@{ex_str}:ratio={ratio:.6f}"
                )
    return warnings


def reconstruct_clean_adj_factor_from_qfq(
    raw_frame: pd.DataFrame,
    qfq_frame: pd.DataFrame,
    *,
    split_down_threshold: float = -0.35,
    split_up_threshold: float = 0.70,
    max_qfq_ret_for_split: float = 0.22,
    min_div_rmb: float = 0.004,
) -> pd.DataFrame:
    """Reconstruct exact multiplicative ``adj_factor`` from raw + additive-QFQ closes.

    Many public Chinese market feeds (including Tencent ``qfq``) adjust dividends
    additively (``qfq[t] = raw[t] / future_splits[t] - future_divs[t]``). Taking
    naive ``qfq / raw`` ratios drifts severely over 10+ year histories for high-yield
    ETFs. This helper isolates true splits first, removes future splits from ``raw``
    to recover a piecewise-constant dividend step function ``raw_s - qfq``, and
    converts each real split and ex-dividend jump into an exact multiplicative factor.
    """
    if raw_frame.empty or "close" not in raw_frame.columns:
        out = raw_frame.copy()
        out["adj_factor"] = pd.Series(1.0, index=out.index, dtype="float64")
        return out
    raw_part = raw_frame.copy()
    raw_part["trade_date"] = pd.to_datetime(raw_part["trade_date"]).dt.normalize()
    raw_part = (
        raw_part.sort_values("trade_date")
        .drop_duplicates("trade_date", keep="last")
        .reset_index(drop=True)
    )
    if qfq_frame is None or qfq_frame.empty:
        raw_part["adj_factor"] = 1.0
        return raw_part
    qfq_part = qfq_frame[["trade_date", "close"]].copy()
    qfq_part["trade_date"] = pd.to_datetime(qfq_part["trade_date"]).dt.normalize()
    qfq_part = qfq_part.drop_duplicates("trade_date", keep="last").rename(
        columns={"close": "_qfq_close"}
    )
    merged = raw_part.merge(qfq_part, on="trade_date", how="left")
    c = pd.to_numeric(merged["close"], errors="coerce").to_numpy(dtype=float)
    q = pd.to_numeric(merged["_qfq_close"], errors="coerce").to_numpy(dtype=float)
    n = len(merged)

    splits: dict[int, float] = {}
    for i in range(1, n):
        if not (math.isfinite(c[i - 1]) and math.isfinite(c[i]) and c[i - 1] > 0 and c[i] > 0):
            continue
        rr = c[i] / c[i - 1] - 1.0
        has_q = math.isfinite(q[i - 1]) and math.isfinite(q[i]) and q[i - 1] > 0 and q[i] > 0
        qr = (q[i] / q[i - 1] - 1.0) if has_q else 0.0
        if (rr < split_down_threshold or rr > split_up_threshold) and (
            not has_q or abs(qr) < max_qfq_ret_for_split
        ):
            exact_mult = (c[i - 1] / c[i]) * (1.0 + qr) if has_q else (c[i - 1] / c[i])
            if exact_mult > 1.5 and abs(exact_mult - round(exact_mult)) < 0.12:
                mult = float(round(exact_mult))
            elif exact_mult < 0.65 and abs(1.0 / exact_mult - round(1.0 / exact_mult)) < 0.12:
                mult = 1.0 / float(round(1.0 / exact_mult))
            else:
                mult = float(exact_mult)
            splits[i] = mult

    fut_split = [1.0] * n
    running = 1.0
    for i in range(n - 1, -1, -1):
        fut_split[i] = running
        if i in splits:
            running *= splits[i]
    raw_s = [c[i] / fut_split[i] if fut_split[i] > 0 else c[i] for i in range(n)]

    divs: dict[int, tuple[float, float]] = {}
    for i in range(1, n):
        if i in splits:
            continue
        if not (math.isfinite(q[i - 1]) and math.isfinite(q[i]) and math.isfinite(raw_s[i - 1])):
            continue
        dv = (raw_s[i - 1] - q[i - 1]) - (raw_s[i] - q[i])
        if min_div_rmb < dv < 0.25 * raw_s[i - 1]:
            divs[i] = (float(dv), float(raw_s[i - 1]))

    adj = [1.0] * n
    for i in range(1, n):
        cur = adj[i - 1]
        if i in splits:
            cur *= splits[i]
        if i in divs:
            dv, rprev = divs[i]
            if rprev > dv > 0:
                cur *= rprev / (rprev - dv)
        adj[i] = round(cur, 10)

    out = merged.drop(columns=["_qfq_close"])
    out["adj_factor"] = adj
    return out


def validate_adjusted_return_bounds(
    market_frame: pd.DataFrame,
    *,
    max_abs_daily_ret: float = 0.22,
) -> list[str]:
    """Check that adjusted close daily returns ``close * adj_factor`` stay within bounds.

    Returns human-readable anomaly descriptions for any bar whose absolute daily
    adjusted return exceeds ``max_abs_daily_ret`` (default 22%, above ChiNext/STAR 20% limit).
    """
    if market_frame.empty or "close" not in market_frame.columns:
        return []
    frame = market_frame.copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    if "adj_factor" not in frame.columns:
        frame["adj_factor"] = 1.0
    if "security_code" not in frame.columns:
        frame["security_code"] = "_single"
    frame = frame.sort_values(["security_code", "trade_date"]).reset_index(drop=True)
    anomalies: list[str] = []
    for code, grp in frame.groupby("security_code", sort=True):
        adj_c = pd.to_numeric(grp["close"], errors="coerce") * pd.to_numeric(
            grp["adj_factor"], errors="coerce"
        )
        rets = adj_c.pct_change(fill_method=None)
        dates = grp["trade_date"].to_list()
        for dt, r in zip(dates, rets.to_list(), strict=False):
            if r is not None and math.isfinite(r) and abs(r) > max_abs_daily_ret:
                anomalies.append(
                    f"adjusted_return_bound_breach:{code}:{pd.Timestamp(dt).date()}:{r:+.4f}"
                )
    return anomalies
