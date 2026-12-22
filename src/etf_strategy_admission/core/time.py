"""Canonical Shanghai timezone normalization and clock helpers."""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Literal, overload
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

SHANGHAI_TZ = "Asia/Shanghai"
_SHANGHAI_ZONE = ZoneInfo(SHANGHAI_TZ)


def shanghai_now_iso(*, timespec: str = "auto") -> str:
    """Return the current wall-clock timestamp in ``Asia/Shanghai`` as an ISO-8601 string."""
    return datetime.now(_SHANGHAI_ZONE).isoformat(timespec=timespec)


def _normalize_single_shanghai_utc(
    value: Any,
    *,
    errors: Literal["raise", "coerce"] = "raise",
) -> pd.Timestamp:
    """Convert a single timestamp-like scalar to UTC, localizing naive values as Asia/Shanghai."""
    if value is None:
        return pd.NaT
    if isinstance(value, (float, np.floating)) and math.isnan(float(value)):
        return pd.NaT
    if not isinstance(value, (str, bytes, datetime, date, pd.Timestamp, np.datetime64)):
        try:
            if pd.isna(value):
                return pd.NaT
        except (TypeError, ValueError):
            pass
    if isinstance(value, str) and not value.strip():
        if errors == "coerce":
            return pd.NaT
        raise ValueError("cannot parse empty string as timestamp")
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        if errors == "coerce":
            return pd.NaT
        raise ValueError(f"invalid timestamp value: {value!r}") from exc
    if pd.isna(ts):
        return pd.NaT
    if ts.tzinfo is None:
        return ts.tz_localize(SHANGHAI_TZ).tz_convert("UTC")
    return ts.tz_convert("UTC")


@overload
def normalize_shanghai_utc(
    values: str | datetime | date | pd.Timestamp | np.datetime64 | None,
    *,
    errors: Literal["raise", "coerce"] = "raise",
) -> pd.Timestamp: ...


@overload
def normalize_shanghai_utc(  # type: ignore[overload-cannot-match]
    values: pd.Series,
    *,
    errors: Literal["raise", "coerce"] = "raise",
) -> pd.Series: ...


@overload
def normalize_shanghai_utc(  # type: ignore[overload-cannot-match]
    values: pd.Index,
    *,
    errors: Literal["raise", "coerce"] = "raise",
) -> pd.DatetimeIndex: ...


def normalize_shanghai_utc(
    values: Any,
    *,
    errors: Literal["raise", "coerce"] = "raise",
) -> pd.Series | pd.DatetimeIndex | pd.Timestamp:
    """Normalize scalars, Series, or Indexes to UTC without bare ``utc=True`` coercion.

    Naive timestamps are explicitly localized to ``Asia/Shanghai`` before
    converting to UTC.  Mixed timezone inputs (e.g. naive strings alongside
    ``+08:00`` and ``Z`` strings) are routed element-by-element so naive values
    are never misattributed to UTC.
    """
    if isinstance(values, pd.Series):
        if values.empty:
            return pd.Series([], index=values.index, name=values.name, dtype="datetime64[ns, UTC]")
        if pd.api.types.is_datetime64_any_dtype(values):
            if values.dt.tz is None:
                return values.dt.tz_localize(SHANGHAI_TZ).dt.tz_convert("UTC")
            return values.dt.tz_convert("UTC")
        converted = [_normalize_single_shanghai_utc(item, errors=errors) for item in values]
        return pd.Series(
            converted, index=values.index, name=values.name, dtype="datetime64[ns, UTC]"
        )

    if isinstance(values, pd.Index):
        if len(values) == 0:
            return pd.DatetimeIndex([], tz="UTC", name=values.name)
        if isinstance(values, pd.DatetimeIndex):
            if values.tz is None:
                return values.tz_localize(SHANGHAI_TZ).tz_convert("UTC")
            return values.tz_convert("UTC")
        converted = [_normalize_single_shanghai_utc(item, errors=errors) for item in values]
        return pd.DatetimeIndex(converted, tz="UTC", name=values.name)

    if isinstance(values, (list, tuple, np.ndarray)):
        converted = [_normalize_single_shanghai_utc(item, errors=errors) for item in values]
        return pd.Series(converted, dtype="datetime64[ns, UTC]")

    return _normalize_single_shanghai_utc(values, errors=errors)


__all__ = [
    "SHANGHAI_TZ",
    "normalize_shanghai_utc",
    "shanghai_now_iso",
]
