"""Configuration and preflight checks for external ETF data adapters.

Network credentials stay outside this repository.  Adapters run on the data
machine and must produce an immutable bundle; the strategy runner consumes
only that bundle and its manifest.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

SCHEMA_VERSION = "etf_data_sources/1.0"
_FORBIDDEN_KEYS = {"password", "token", "secret", "api_key", "cookie"}


def load_source_config(path: str | Path) -> dict[str, Any]:
    source_path = Path(path).expanduser().resolve()
    raw = yaml.safe_load(source_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported ETF data source config schema")
    sources = raw.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("data source config must contain at least one source")
    seen: set[str] = set()
    for item in sources:
        if not isinstance(item, dict):
            raise ValueError("data source entry must be a mapping")
        source_id = str(item.get("source_id", ""))
        adapter = str(item.get("adapter", ""))
        endpoint = str(item.get("endpoint", ""))
        if not source_id or source_id in seen:
            raise ValueError(f"duplicate or missing source_id: {source_id}")
        if not adapter or not endpoint:
            raise ValueError(f"source is missing adapter/endpoint: {source_id}")
        forbidden = sorted(_FORBIDDEN_KEYS.intersection(item))
        if forbidden:
            raise ValueError(f"secrets must not be stored in source config: {forbidden}")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"https", "file"}:
            raise ValueError(f"source endpoint must use https or file scheme: {source_id}")
        seen.add(source_id)
    return raw


def source_catalog(path: str | Path) -> dict[str, dict[str, Any]]:
    raw = load_source_config(path)
    return {str(item["source_id"]): item for item in raw["sources"]}


__all__ = ["SCHEMA_VERSION", "load_source_config", "source_catalog"]
