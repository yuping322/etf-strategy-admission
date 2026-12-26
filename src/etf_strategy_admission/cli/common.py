"""Shared parser, logging, and output helpers for the CLI package."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("etf_strategy_admission.cli")


def emit_text(text: str | Path) -> None:
    """Write an exact command output line to stdout."""
    sys.stdout.write(f"{text}\n")


def emit_json(
    payload: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = True,
    ensure_ascii: bool = True,
    default: Any = None,
) -> None:
    """Write a serialized JSON payload to stdout preserving formatting contracts."""
    emit_text(
        json.dumps(
            payload,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
            default=default,
            allow_nan=False,
        )
    )


def cli_attr(name: str) -> Any:
    """Resolve a symbol through the ``etf_strategy_admission.cli`` package.

    This preserves monkeypatch compatibility for tests that patch attributes on
    the top-level ``cli`` module directly (e.g. ``monkeypatch.setattr(cli, ...)``).
    """
    pkg = sys.modules.get("etf_strategy_admission.cli")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    raise AttributeError(f"etf_strategy_admission.cli has no attribute {name!r}")


def bind_calendar_overrides(project_root: Path | None) -> None:
    """Bind ``ETF_XSHG_CALENDAR_OVERRIDES`` when a project override file exists."""
    if os.environ.get("ETF_XSHG_CALENDAR_OVERRIDES"):
        return
    if project_root is None:
        return
    candidate = (
        Path(project_root).expanduser().resolve() / "config" / "xshg_calendar_overrides.yaml"
    )
    if candidate.is_file():
        os.environ["ETF_XSHG_CALENDAR_OVERRIDES"] = str(candidate)
        logger.debug("Bound ETF_XSHG_CALENDAR_OVERRIDES=%s", candidate)


def read_frame(path: Path) -> Any:
    """Read a CSV or Parquet table into a pandas DataFrame preserving code strings."""
    import pandas as pd

    from ..core.io import CODE_COLUMN_DTYPES, read_table

    if path.suffix.lower() in {".parquet", ".pq", ".csv", ".tsv"}:
        return read_table(path)
    return pd.read_csv(path, dtype=CODE_COLUMN_DTYPES)


def parse_dataset_schemas(items: list[str]) -> dict[str, str]:
    """Parse repeated ``NAME=VERSION`` dataset schema arguments."""
    schemas: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise SystemExit("--dataset-schema must be NAME=VERSION")
        name, version = item.split("=", 1)
        schemas[name] = version
    return schemas


def resolve_baseline_run(path: Path) -> Path:
    """Resolve ``--baseline-run`` whether given a manifest file or a run directory."""
    if path.is_file():
        return path
    if path.is_dir():
        for candidate_name in ("manifest.json", "run_manifest.json", "baseline.json"):
            candidate = path / candidate_name
            if candidate.is_file():
                return candidate
        raise FileNotFoundError(
            f"baseline run directory contains no manifest.json / run_manifest.json: {path}"
        )
    return path
