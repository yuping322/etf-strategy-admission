"""Canonical SHA-256 hashing helpers for bytes, files, and DataFrames."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

_DEFAULT_CHUNK_SIZE = 1024 * 1024


def sha256_bytes(data: bytes | bytearray | memoryview) -> str:
    """Return the lowercase hex SHA-256 digest of a byte buffer."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path, *, chunk_size: int = _DEFAULT_CHUNK_SIZE) -> str:
    """Stream a file in fixed-size chunks and return its lowercase hex SHA-256 digest."""
    if chunk_size < 1:
        raise ValueError(f"chunk_size must be >= 1, got {chunk_size}")
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_dataframe(df: pd.DataFrame) -> str:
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
        json.dumps(header, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    )
    digest.update(b"\n")
    digest.update(f"{len(work)}\n".encode())
    if len(work) > 0:
        row_hashes = pd.util.hash_pandas_object(work, index=True).to_numpy(dtype=np.uint64)
        digest.update(row_hashes.tobytes())
    return digest.hexdigest()


def hash_frame_canonical(frame: pd.DataFrame) -> str:
    """Hash a DataFrame via canonical UTC timestamp strings for idempotent replay."""
    if frame.empty:
        return hashlib.sha256(b"empty").hexdigest()
    canonical = frame.copy()
    for column in canonical.columns:
        series = canonical[column]
        if isinstance(series.dtype, pd.DatetimeTZDtype) or pd.api.types.is_datetime64_any_dtype(
            series.dtype
        ):
            normalized = pd.to_datetime(series, errors="coerce", utc=True).dt.strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            )
            canonical[column] = normalized.fillna("<NA>")
    ordered = (
        canonical.sort_index(axis=1)
        .sort_values(list(canonical.columns), kind="mergesort")
        .reset_index(drop=True)
    )
    return hashlib.sha256(
        pd.util.hash_pandas_object(ordered, index=True).to_numpy().tobytes()
    ).hexdigest()


__all__ = [
    "hash_frame_canonical",
    "sha256_bytes",
    "sha256_dataframe",
    "sha256_file",
]
