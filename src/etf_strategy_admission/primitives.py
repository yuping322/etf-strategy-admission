"""Single-source-of-truth low-level primitives for time, types, hashing, and safe I/O."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, overload

import numpy as np
import pandas as pd

SHANGHAI_TZ = "Asia/Shanghai"

_TRUE_STRINGS = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_STRINGS = frozenset({"false", "0", "no", "n", "off"})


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


def parse_strict_bool(value: Any, field_name: str = "") -> bool:
    """Strictly parse a boolean value, rejecting ``"false"``/``"0"``/``NaN`` misconversion."""
    label = field_name or "value"
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if value is None:
        raise ValueError(f"invalid boolean for {label}: {value!r}")
    if isinstance(value, (int, np.integer)):
        if int(value) == 1:
            return True
        if int(value) == 0:
            return False
        raise ValueError(f"invalid boolean for {label}: {value!r}")
    if isinstance(value, (float, np.floating)):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"invalid boolean for {label}: {value!r}")
        if fval == 1.0:
            return True
        if fval == 0.0:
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


def atomic_write_text(path: str | Path, content: str, *, encoding: str = "utf-8") -> Path:
    """Atomically write UTF-8 text via a same-directory temporary file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")


def load_strict_json(path: str | Path) -> Any:
    """Load JSON from ``path`` while rejecting non-standard ``NaN``/``Infinity`` tokens."""
    text = Path(path).read_text(encoding="utf-8")
    return json.loads(text, parse_constant=_reject_json_constant)


def ensure_relative_path(base: str | Path, target: str | Path) -> Path:
    """Resolve ``target`` relative to ``base`` and reject path traversal escapes."""
    base_resolved = Path(base).resolve()
    target_path = Path(target)
    candidate = (
        target_path.resolve()
        if target_path.is_absolute()
        else (base_resolved / target_path).resolve()
    )
    if not candidate.is_relative_to(base_resolved):
        raise ValueError(f"path escapes base directory: {target} is not within {base}")
    return candidate


def canonical_frame_sha256(df: pd.DataFrame) -> str:
    """Compute a deterministic SHA-256 digest over a DataFrame's schema, dtypes, and rows.

    Columns are sorted by name, a ``(column, dtype)`` header is included in the
    digest, and datetime columns are normalized to nanosecond precision (with
    tz-aware columns normalized to UTC) so parquet/memory round-trips hash
    identically.
    """
    cols = sorted(df.columns, key=str)
    work = df.loc[:, cols].copy()

    for col in cols:
        series = work[col]
        if pd.api.types.is_datetime64_any_dtype(series):
            if series.dt.tz is not None:
                work[col] = series.dt.tz_convert("UTC").astype("datetime64[ns, UTC]")
            else:
                work[col] = series.astype("datetime64[ns]")

    if not work.empty and cols:
        try:
            work = work.sort_values(cols, kind="mergesort", na_position="last")
        except TypeError:
            sort_keys = pd.DataFrame(
                {col: work[col].map(lambda v: "" if pd.isna(v) else str(v)) for col in cols},
                index=work.index,
            )
            order = sort_keys.sort_values(cols, kind="mergesort").index
            work = work.loc[order]
    work = work.reset_index(drop=True)

    header = [[str(col), str(work[col].dtype)] for col in cols]
    digest = hashlib.sha256()
    digest.update(
        json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    digest.update(b"\n")
    digest.update(f"{len(work)}\n".encode())
    if len(work) > 0:
        row_hashes = pd.util.hash_pandas_object(work, index=True).to_numpy(dtype=np.uint64)
        digest.update(row_hashes.tobytes())
    return digest.hexdigest()


__all__ = [
    "SHANGHAI_TZ",
    "atomic_write_text",
    "canonical_frame_sha256",
    "ensure_relative_path",
    "load_strict_json",
    "normalize_shanghai_utc",
    "parse_strict_bool",
    "parse_strict_bool_series",
    "require_finite_float",
]
