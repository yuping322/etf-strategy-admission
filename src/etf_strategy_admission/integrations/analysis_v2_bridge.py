"""Optional pinned analysis_v2 bridge.

The admission runtime remains usable with fixtures when analysis_v2 is absent.
Production/admission deployments can require the bridge contract explicitly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import pandas as pd

_TRUE_FLAGS = frozenset({"true", "1", "yes", "y", "on", "t", "是"})
_FALSE_FLAGS = frozenset({"false", "0", "no", "n", "off", "f", "否", ""})


def _parse_bool_flag(value: object, *, field_name: str = "cross_border") -> bool:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return False
    try:
        if pd.isna(value):
            return False
    except (TypeError, ValueError):
        pass
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"invalid boolean value for {field_name}: {value!r}")
        if value == 1:
            return True
        if value == 0:
            return False
        raise ValueError(f"invalid boolean value for {field_name}: {value!r}")
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_FLAGS:
            return True
        if normalized in _FALSE_FLAGS:
            return False
        raise ValueError(f"invalid boolean value for {field_name}: {value!r}")
    raise ValueError(f"invalid boolean value for {field_name}: {value!r}")


@dataclass(frozen=True)
class BridgeContract:
    available: bool
    package_version: str
    api_version: str
    reason: str = ""


def contract_info() -> BridgeContract:
    try:
        import analysis_v2  # type: ignore[import-not-found]
    except ImportError as exc:
        return BridgeContract(False, "", "", f"analysis_v2 unavailable: {exc}")
    version = str(getattr(analysis_v2, "__version__", "unknown"))
    return BridgeContract(True, version, "etf_admission/1.0")


def calculate_metrics(returns: Any) -> Any:
    """Delegate to a public analysis_v2 API when the optional package is installed."""
    try:
        from analysis_v2.evaluation.unified import FactorEval  # type: ignore[import-not-found]
    except ImportError:
        return None
    evaluator = FactorEval()
    return evaluator.significance(pd.Series(returns))


def load_market_data(start: str, end: str) -> dict[str, pd.DataFrame] | None:
    """Read market panels through analysis_v2's public API, if available."""
    try:
        from analysis_v2.api import load_market_data as loader  # type: ignore[import-not-found]
    except ImportError:
        return None
    return loader(start, end)


def load_etf_market_panel(
    start: str,
    end: str,
    *,
    symbols: list[str] | None = None,
) -> pd.DataFrame | dict[str, pd.DataFrame] | None:
    """Load ETF OHLCV through analysis_v2's documented ETF pool module.

    ``load_etf_ohlcv_panel`` is the stable dict-of-panels API in the current
    release.  The older wide-panel function remains a compatibility fallback
    for an already reviewed release with the earlier public surface.
    """
    try:
        from analysis_v2.data.etf_pool import (  # type: ignore[import-not-found]
            load_etf_ohlcv_panel,
        )
    except ImportError:
        try:
            from analysis_v2.data.etf_pool import load_etf_panel  # type: ignore[import-not-found]
        except ImportError:
            return None
        frame = load_etf_panel(symbols=symbols, start=start, end=end)
        return frame if isinstance(frame, pd.DataFrame) else None
    panels = load_etf_ohlcv_panel(symbols=symbols, start=start, end=end)
    return panels if isinstance(panels, dict) else None


def load_analysis_v2_benchmark(benchmark_id: str, start: str, end: str) -> pd.DataFrame:
    """Load and normalize a benchmark through an analysis_v2 public API.

    The preferred release contract is ``analysis_v2.api.load_benchmark_returns``.
    Older releases may expose only ``DataSource.get_index_daily``; that method
    is accepted as a compatibility fallback and converted from close prices to
    daily returns.  Unsupported releases return an empty frame so the bundle
    exporter fails closed instead of inventing benchmark data.
    """
    try:
        from analysis_v2 import api  # type: ignore[import-not-found]
    except ImportError:
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])

    loader = getattr(api, "load_benchmark_returns", None)
    if callable(loader):
        frame = loader(benchmark_id, start, end)
        return _normalize_benchmark_returns(frame)

    try:
        from analysis_v2.data import get_data_source  # type: ignore[import-not-found]
    except ImportError:
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])
    source = get_data_source()
    index_loader = getattr(source, "get_index_daily", None)
    if not callable(index_loader):
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])
    try:
        frame = index_loader(benchmark_id, start_date=start, end_date=end)
    except (NotImplementedError, TypeError):
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])
    date_column = _first_column(frame, ("trade_date", "date", "日期"))
    close_column = _first_column(frame, ("close", "收盘", "收盘价"))
    if date_column is None or close_column is None:
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])
    ordered = (
        pd.DataFrame(
            {
                "trade_date": pd.to_datetime(frame[date_column], errors="coerce"),
                "close": pd.to_numeric(frame[close_column], errors="coerce"),
            }
        )
        .dropna(subset=["trade_date", "close"])
        .sort_values("trade_date", kind="mergesort")
        .drop_duplicates("trade_date", keep="last")
        .reset_index(drop=True)
    )
    result = pd.DataFrame(
        {
            "trade_date": ordered["trade_date"],
            "benchmark_return": ordered["close"].pct_change(fill_method=None),
        }
    )
    return result.dropna(subset=["trade_date", "benchmark_return"]).reset_index(drop=True)


def load_analysis_v2_dataset(logical_name: str, start: str, end: str) -> pd.DataFrame | None:
    """Load a declared optional dataset through an analysis_v2 public contract.

    Optional datasets are deliberately not guessed from private cache paths. A
    locked release may provide ``load_etf_dataset``; otherwise the function
    returns ``None`` and ``data-bundle-export`` reports a hard, actionable
    missing-data error.
    """
    try:
        from analysis_v2 import api  # type: ignore[import-not-found]
    except ImportError:
        return None
    loader = getattr(api, "load_etf_dataset", None)
    if not callable(loader):
        return None
    frame = loader(logical_name, start, end)
    return frame.copy() if isinstance(frame, pd.DataFrame) else None


def _normalize_benchmark_returns(frame: object) -> pd.DataFrame:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])
    date_column = _first_column(frame, ("trade_date", "date", "日期"))
    return_column = _first_column(frame, ("benchmark_return", "return", "daily_return", "收益率"))
    if date_column is None or return_column is None:
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])
    return (
        pd.DataFrame(
            {
                "trade_date": pd.to_datetime(frame[date_column], errors="coerce"),
                "benchmark_return": pd.to_numeric(frame[return_column], errors="coerce"),
            }
        )
        .dropna(subset=["trade_date", "benchmark_return"])
        .sort_values("trade_date", kind="mergesort")
        .drop_duplicates("trade_date", keep="last")
        .reset_index(drop=True)
    )


def load_etf_instrument_master() -> pd.DataFrame:
    """Normalize the upstream ETF list into the admission instrument schema."""
    try:
        from analysis_v2.data import get_data_source  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("analysis_v2 data-source API is unavailable") from exc
    source = get_data_source()
    loader = getattr(source, "get_etf_list", None)
    if loader is None:
        raise RuntimeError("analysis_v2 ETF list API is unavailable")
    raw = loader()
    if raw is None or raw.empty:
        raise RuntimeError("analysis_v2 ETF instrument list is empty")
    code_column = _first_column(raw, ("etf_code", "基金代码", "代码", "symbol"))
    if code_column is None:
        raise ValueError("analysis_v2 ETF list has no code column")
    listing_column = _first_column(raw, ("listing_date", "上市日期", "成立日期"))
    result = pd.DataFrame({"security_code": raw[code_column].astype(str).str.strip().str.upper()})
    result["listing_date"] = (
        pd.to_datetime(raw[listing_column], errors="coerce")
        if listing_column is not None
        else pd.Timestamp("1900-01-01")
    )
    delisting_column = _first_column(raw, ("delisting_date", "终止上市日期"))
    result["delisting_date"] = (
        pd.to_datetime(raw[delisting_column], errors="coerce")
        if delisting_column is not None
        else pd.NaT
    )
    result["asset_type"] = _column_or_default(raw, ("asset_type", "资产类型"), "etf")
    result["sleeve"] = _column_or_default(raw, ("sleeve", "风格", "类型"), "unknown")
    result["tracking_index_id"] = _column_or_default(
        raw, ("tracking_index_id", "跟踪指数代码", "指数代码"), result["security_code"]
    )
    result["clone_group_id"] = _column_or_default(
        raw, ("clone_group_id", "同质组", "复制组"), result["security_code"]
    )
    cross_border_column = _first_column(raw, ("cross_border", "跨境", "境外投资"))
    result["cross_border"] = (
        pd.Series(
            [_parse_bool_flag(v, field_name="cross_border") for v in raw[cross_border_column]],
            index=raw.index,
            dtype=bool,
        )
        if cross_border_column is not None
        else False
    )
    result["currency"] = _column_or_default(raw, ("currency", "币种"), "CNY")
    exchange_column = _first_column(raw, ("exchange", "交易所"))
    result["exchange"] = (
        raw[exchange_column].fillna("UNKNOWN")
        if exchange_column is not None
        else result["security_code"].str[-2:].map({"SH": "SSE", "SZ": "SZSE"}).fillna("UNKNOWN")
    )
    return (
        result.drop_duplicates("security_code", keep="first")
        .sort_values("security_code", kind="mergesort")
        .reset_index(drop=True)
    )


def _first_column(frame: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
    return next((column for column in candidates if column in frame.columns), None)


def _column_or_default(
    frame: pd.DataFrame,
    candidates: tuple[str, ...],
    default: object,
) -> pd.Series:
    column = _first_column(frame, candidates)
    if column is None:
        if isinstance(default, pd.Series):
            return default.copy()
        return pd.Series(default, index=frame.index)
    return frame[column].fillna(default)


def factor_availability(start: str, end: str) -> dict[str, dict[str, bool]] | None:
    """Expose analysis_v2 availability without importing its private modules."""
    try:
        from analysis_v2.api import factor_availability as checker  # type: ignore[import-not-found]
    except ImportError:
        return None
    return checker(start, end)
