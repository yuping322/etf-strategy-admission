"""Canonical strict parsing and trade-date normalization helpers."""

from __future__ import annotations

import importlib
import math
import os
from typing import Any, overload

import numpy as np
import pandas as pd

from .time import SHANGHAI_TZ

_TRUE_STRINGS = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_STRINGS = frozenset({"false", "0", "no", "n", "off"})


def checked_session_index(values: pd.Index) -> pd.DatetimeIndex:
    """Decode calendar dates without treating numeric inputs as epoch offsets."""
    if isinstance(values, pd.DatetimeIndex):
        stamps = values
    else:
        decoded = []
        for value in values:
            if isinstance(value, (int, float, np.number, bool)):
                if not isinstance(value, (int, np.integer)) or len(str(value)) != 8:
                    raise ValueError("Expected YYYYMMDD integer trade dates")
                value = str(value)
            decoded.append(pd.Timestamp(value))
        stamps = pd.DatetimeIndex(decoded)
    if stamps.hasnans:
        raise ValueError("Invalid trade_date")
    if stamps.tz is not None:
        stamps = stamps.tz_convert(SHANGHAI_TZ).tz_localize(None)
    return stamps


def parse_report_bool_series(values: pd.Series) -> pd.Series:
    """Interpret historical report flags. Missing and unknown values are false."""

    def _one(value: Any) -> bool:
        if pd.isna(value):
            return False
        if isinstance(value, (bool, np.bool_)):
            return bool(value)
        if isinstance(value, (int, np.integer, float, np.floating)):
            return bool(value != 0)
        text = str(value).strip().lower()
        if text in {"true", "1", "yes", "y", "t"}:
            return True
        if text in {"false", "0", "no", "n", "f", "", "none", "nan", "null"}:
            return False
        return False

    return pd.Series([_one(v) for v in values], index=values.index, dtype=bool)


def parse_strict_bool(value: Any, field_name: str = "") -> bool:
    """Strictly parse a boolean value, rejecting ``"false"``/``"0"``/``NaN`` misconversion."""
    label = field_name or "value"
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if value is None:
        raise ValueError(f"invalid boolean for {label}: {value!r}")
    if isinstance(value, (int, np.integer)):
        ival = int(value)
        if ival == 1:
            return True
        if ival == 0:
            return False
        raise ValueError(f"invalid boolean for {label}: {value!r}")
    if isinstance(value, (float, np.floating)):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"invalid boolean for {label}: {value!r}")
        if fval.is_integer():
            ival = int(fval)
            if ival == 1:
                return True
            if ival == 0:
                return False
        raise ValueError(f"invalid boolean for {label}: {value!r}")
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE_STRINGS:
            return True
        if token in _FALSE_STRINGS:
            return False
        raise ValueError(f"invalid boolean for {label}: {value!r}")
    raise ValueError(f"invalid boolean for {label}: {value!r}")


def parse_strict_bool_series(
    series: pd.Series,
    default: bool = False,
    *,
    field_name: str = "",
) -> pd.Series:
    """Strictly parse a boolean Series, mapping null/NaN entries to ``default``."""
    default_bool = parse_strict_bool(default, field_name="default")
    label = field_name or (str(series.name) if series.name is not None else "series")
    parsed: list[bool] = []
    for item in series:
        if item is None:
            parsed.append(default_bool)
            continue
        if isinstance(item, (float, np.floating)) and math.isnan(float(item)):
            parsed.append(default_bool)
            continue
        if not isinstance(item, (str, bytes)):
            try:
                if pd.isna(item):
                    parsed.append(default_bool)
                    continue
            except (TypeError, ValueError):
                pass
        parsed.append(parse_strict_bool(item, field_name=label))
    return pd.Series(parsed, index=series.index, name=series.name, dtype=bool)


def require_finite_float(value: Any, field_name: str = "") -> float:
    """Convert ``value`` to a finite float, rejecting booleans, NaN, and ±Infinity."""
    label = field_name or "value"
    if isinstance(value, (bool, np.bool_)) or value is None:
        raise ValueError(f"{label} must be a finite float, got {value!r}")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite float, got {value!r}") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite float, got {value!r}")
    return result


def coerce_finite_float(value: Any, default: float) -> float:
    """Coerce config/numeric ``value`` to a finite float, rejecting booleans/NaN/Inf."""
    if isinstance(value, (bool, np.bool_)) or not isinstance(
        value, (int, float, np.integer, np.floating, str)
    ):
        return float(default)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float(default)
    return parsed if math.isfinite(parsed) else float(default)


def coerce_finite_int(
    value: Any,
    default: int,
    *,
    minimum: int | None = None,
) -> int:
    """Coerce config/numeric ``value`` to an int via finite float, rejecting booleans/NaN/Inf."""
    if isinstance(value, (bool, np.bool_)) or not isinstance(
        value, (int, float, np.integer, np.floating, str)
    ):
        result = int(default)
    else:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            result = int(default)
        else:
            result = int(parsed) if math.isfinite(parsed) else int(default)
    return max(minimum, result) if minimum is not None else result



_VALID_DATA_ENGINES = frozenset({"auto", "qdata", "legacy"})


def resolve_data_engine(
    engine: str | None = None,
    *,
    env_var: str = "ETF_ADMISSION_DATA_ENGINE",
    default: str = "auto",
    qdata_available: bool | None = None,
) -> str:
    """Resolve data export/sync engine ('qdata' or 'legacy') with fail-closed validation.

    CLI ``--engine`` (when not ``None``) takes precedence over ``env_var``;
    when both are omitted (or empty), falls back to ``default`` (``"auto"`` by default,
    where ``"auto"`` selects ``"qdata"`` if the qdata v2 exporter is importable, else
    ``"legacy"``). Invalid engine names raise ``ValueError`` instead of silently
    falling back.
    """
    fallback = str(default).strip().lower()
    if fallback not in _VALID_DATA_ENGINES:
        raise ValueError(
            f"Unsupported default data engine {default!r}; expected one of "
            f"{sorted(_VALID_DATA_ENGINES)}"
        )
    raw = engine if engine is not None else os.environ.get(env_var, fallback)
    mode = str(raw).strip().lower()
    if not mode:
        mode = fallback
    if mode not in _VALID_DATA_ENGINES:
        raise ValueError(
            f"Unsupported data engine {raw!r}; expected one of {sorted(_VALID_DATA_ENGINES)}"
        )
    if qdata_available is not None:
        if mode == "auto":
            return "qdata" if qdata_available else "legacy"
        return mode
    if mode == "legacy":
        return "legacy"
    try:
        sdk = importlib.import_module("qdata")
    except ModuleNotFoundError as exc:
        if exc.name == "qdata" and mode == "auto":
            return "legacy"
        raise
    sdk_version = getattr(sdk, "__version__", "")
    if not isinstance(sdk_version, str) or not sdk_version.startswith("2."):
        if mode == "auto":
            return "legacy"
        raise RuntimeError("qdata v2 required. Install with pip install -r requirements-qdata.txt")
    # A broken installation must not silently change the data source.
    importlib.import_module("qdata.export.etf_bundle")
    return "qdata"


@overload
def normalize_trade_date(values: pd.Series) -> pd.Series: ...


@overload
def normalize_trade_date(values: pd.Index) -> pd.DatetimeIndex: ...  # type: ignore[overload-cannot-match]


@overload
def normalize_trade_date(values: Any) -> pd.Timestamp: ...  # type: ignore[overload-cannot-match]


def normalize_trade_date(values: Any) -> pd.Series | pd.DatetimeIndex | pd.Timestamp:
    """Normalize trade-date scalars, Series, or Indexes to tz-naive Shanghai midnight.

    Timezone-aware inputs are converted to ``Asia/Shanghai`` before dropping
    timezone info and normalizing to midnight.  Unparseable values coerce to
    ``NaT``.
    """
    if isinstance(values, pd.Series):
        parsed = pd.to_datetime(values, errors="coerce")
        if isinstance(parsed.dtype, pd.DatetimeTZDtype):
            parsed = parsed.dt.tz_convert(SHANGHAI_TZ).dt.tz_localize(None)
        return parsed.dt.normalize()
    if isinstance(values, pd.Index):
        parsed_idx = pd.to_datetime(values, errors="coerce")
        if isinstance(parsed_idx, pd.DatetimeIndex):
            if parsed_idx.tz is not None:
                parsed_idx = parsed_idx.tz_convert(SHANGHAI_TZ).tz_localize(None)
            return parsed_idx.normalize()
        return pd.DatetimeIndex(parsed_idx).normalize()
    ts = pd.to_datetime(values, errors="coerce")
    if pd.isna(ts):
        return pd.NaT
    if not isinstance(ts, pd.Timestamp):
        ts = pd.Timestamp(ts)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(SHANGHAI_TZ).tz_localize(None)
    return ts.normalize()


def require_trade_date(value: Any, field_name: str = "") -> pd.Timestamp:
    """Parse ``value`` to tz-naive Shanghai midnight, raising ValueError on invalid input."""
    label = field_name or "trade_date"
    if value is None or isinstance(value, (bool, np.bool_)):
        raise ValueError(f"invalid {label}: {value!r}")
    ts = normalize_trade_date(value)
    if pd.isna(ts):
        raise ValueError(f"invalid {label}: {value!r}")
    return ts


__all__ = [
    "coerce_finite_float",
    "coerce_finite_int",
    "normalize_trade_date",
    "parse_strict_bool",
    "parse_strict_bool_series",
    "require_finite_float",
    "require_trade_date",
    "resolve_data_engine",
]
