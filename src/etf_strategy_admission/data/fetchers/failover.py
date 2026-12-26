"""Primary/secondary ETF market data failover orchestration (F-03 / WP2).

Source adapters live in ``sources.py``, Eastmoney parsing helpers live in
``eastmoney_parser.py``, and corporate action / adj_factor logic lives in
``etf_strategy_admission.data.corporate_actions``. All previously exported
public and private symbols are re-exported here for backward compatibility.
"""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable

import pandas as pd

from ...core.parsing import normalize_trade_date
from ..corporate_actions import (
    CORPORATE_ACTION_COLUMNS,
    align_corporate_actions_ex_dates,
    anchor_adj_factor,
    check_unexplained_adj_factor_jumps,
    compute_multiplicative_adj_factor,
    derive_corporate_actions_from_adj_factor,
    reconstruct_clean_adj_factor_from_qfq,
    resolve_corporate_actions_per_symbol,
    synthesize_missing_corporate_actions_from_adj_factor,
    validate_adjusted_return_bounds,
)
from .base import (
    AdjustMode,
    FetchResult,
    MarketDataFetcher,
    validate_price_continuity,
)
from .eastmoney_parser import (
    _EASTMONEY_FQT,
    DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT,
    parse_eastmoney_corporate_actions_html,
    parse_eastmoney_kline_rows,
)
from .sources import (
    DEFAULT_EASTMONEY_KLINE_ENDPOINT,
    DEFAULT_TENCENT_ENDPOINT,
    EASTMONEY_KLINE_ENDPOINT_FALLBACKS,
    EastmoneyKlineFetcher,
    PurchasedExportFetcher,
    TencentFqklineFetcher,
    fetch_corporate_actions,
)

logger = logging.getLogger(__name__)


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
                raw_part["trade_date"] = normalize_trade_date(raw_part["trade_date"])
                hfq_part = hfq_df[["trade_date", "close"]].copy()
                hfq_part["trade_date"] = normalize_trade_date(hfq_part["trade_date"])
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


__all__ = [
    "CORPORATE_ACTION_COLUMNS",
    "DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT",
    "DEFAULT_EASTMONEY_KLINE_ENDPOINT",
    "DEFAULT_TENCENT_ENDPOINT",
    "EASTMONEY_KLINE_ENDPOINT_FALLBACKS",
    "EastmoneyKlineFetcher",
    "FailoverMarketDataFetcher",
    "PurchasedExportFetcher",
    "TencentFqklineFetcher",
    "_EASTMONEY_FQT",
    "_call_fetcher_daily",
    "align_corporate_actions_ex_dates",
    "anchor_adj_factor",
    "check_unexplained_adj_factor_jumps",
    "compute_multiplicative_adj_factor",
    "derive_corporate_actions_from_adj_factor",
    "fetch_corporate_actions",
    "fetch_dual_basis_daily",
    "logger",
    "parse_eastmoney_corporate_actions_html",
    "parse_eastmoney_kline_rows",
    "reconstruct_clean_adj_factor_from_qfq",
    "resolve_corporate_actions_per_symbol",
    "synthesize_missing_corporate_actions_from_adj_factor",
    "validate_adjusted_return_bounds",
]
