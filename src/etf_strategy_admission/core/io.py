"""Canonical atomic file writers and strict readers."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd


def _fsync_and_replace(tmp_path: Path, target: Path) -> None:
    os.replace(tmp_path, target)


def _cleanup_tmp(tmp_path: Path) -> None:
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass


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
        _fsync_and_replace(tmp_path, target)
    except BaseException:
        _cleanup_tmp(tmp_path)
        raise
    return target


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
    ensure_ascii: bool = False,
    allow_nan: bool = False,
    default: Callable[[Any], Any] | None = str,
    encoding: str = "utf-8",
) -> Path:
    """Atomically serialize ``payload`` as JSON via same-directory temp file and ``os.replace``."""
    if allow_nan:
        raise ValueError("allow_nan=True is forbidden; strict RFC-8259 JSON is required")
    serialized = json.dumps(
        payload,
        indent=indent,
        sort_keys=sort_keys,
        ensure_ascii=ensure_ascii,
        allow_nan=False,
        default=default,
    )
    return atomic_write_text(path, serialized, encoding=encoding)


def atomic_write_parquet(
    path: str | Path,
    frame: pd.DataFrame,
    *,
    index: bool = False,
    **kwargs: Any,
) -> Path:
    """Atomically write a DataFrame to Parquet via same-directory temp file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        frame.to_parquet(tmp_path, index=index, **kwargs)
        with tmp_path.open("rb") as handle:
            os.fsync(handle.fileno())
        _fsync_and_replace(tmp_path, target)
    except BaseException:
        _cleanup_tmp(tmp_path)
        raise
    return target


def atomic_write_csv(
    path: str | Path,
    frame: pd.DataFrame,
    *,
    index: bool = False,
    encoding: str = "utf-8",
    **kwargs: Any,
) -> Path:
    """Atomically write a DataFrame to CSV via same-directory temp file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as handle:
            frame.to_csv(handle, index=index, **kwargs)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_and_replace(tmp_path, target)
    except BaseException:
        _cleanup_tmp(tmp_path)
        raise
    return target


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")


def read_json(
    path: str | Path,
    *,
    strict: bool = True,
    encoding: str = "utf-8",
) -> Any:
    """Load JSON from ``path``, rejecting non-standard ``NaN``/``Infinity`` when ``strict=True``."""
    text = Path(path).read_text(encoding=encoding)
    if strict:
        return json.loads(text, parse_constant=_reject_json_constant)
    return json.loads(text)


def load_strict_json(path: str | Path) -> Any:
    """Load JSON from ``path`` while rejecting non-standard ``NaN``/``Infinity`` tokens."""
    return read_json(path, strict=True)


CODE_COLUMN_DTYPES: dict[str, Any] = {
    "security_code": str,
    "symbol": str,
    "benchmark_code": str,
    "index_code": str,
}


def _csv_kwargs_with_code_dtypes(kwargs: dict[str, Any]) -> dict[str, Any]:
    merged = dict(kwargs)
    caller_dtype = merged.get("dtype")
    if caller_dtype is None:
        merged["dtype"] = dict(CODE_COLUMN_DTYPES)
    elif isinstance(caller_dtype, dict):
        merged["dtype"] = {**CODE_COLUMN_DTYPES, **caller_dtype}
    return merged


def read_table(path: str | Path, **kwargs: Any) -> pd.DataFrame:
    """Read a tabular file or parquet directory while preserving leading-zero code columns."""
    target = Path(path)
    if target.is_dir():
        return pd.read_parquet(target, **kwargs)
    suffix = target.suffix.lower()
    if suffix in {".parquet", ".pq"}:
        return pd.read_parquet(target, **kwargs)
    if suffix == ".csv":
        return pd.read_csv(target, **_csv_kwargs_with_code_dtypes(kwargs))
    if suffix == ".tsv":
        csv_kwargs = _csv_kwargs_with_code_dtypes(kwargs)
        csv_kwargs.setdefault("sep", "\t")
        return pd.read_csv(target, **csv_kwargs)
    raise ValueError(f"unsupported table format for {target}: {suffix!r}")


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


__all__ = [
    "CODE_COLUMN_DTYPES",
    "atomic_write_csv",
    "atomic_write_json",
    "atomic_write_parquet",
    "atomic_write_text",
    "ensure_relative_path",
    "load_strict_json",
    "read_json",
    "read_table",
]
