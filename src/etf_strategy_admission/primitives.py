"""Single-source-of-truth low-level primitives for time, types, hashing, and safe I/O.

This module re-exports the canonical implementations from ``etf_strategy_admission.core``
to preserve backward compatibility for existing callers.
"""

from __future__ import annotations

from .core.hashing import sha256_dataframe as canonical_frame_sha256
from .core.io import atomic_write_text, ensure_relative_path, load_strict_json
from .core.parsing import parse_strict_bool, parse_strict_bool_series, require_finite_float
from .core.time import SHANGHAI_TZ, normalize_shanghai_utc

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
