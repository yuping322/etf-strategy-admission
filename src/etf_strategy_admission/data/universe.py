"""Versioned strategy universe membership contracts."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from ..core.parsing import normalize_trade_date

SCHEMA_VERSION = "universe_membership/1.0"


def build_membership(
    instruments: pd.DataFrame,
    *,
    universe_id: str,
    tradable_codes: set[str],
    source_evidence_id: str = "instrument_master",
    signal_only_codes: set[str] | None = None,
    effective_from: str = "1900-01-01",
) -> pd.DataFrame:
    """Build an explicit immutable membership table for one strategy universe.

    The source instrument master is never handed to a strategy directly.  A
    deployment can replace this deterministic default with an approved table
    carrying the same schema and hash.
    """
    if not universe_id:
        raise ValueError("universe_id is required")
    if "security_code" not in instruments:
        raise ValueError("instrument master missing security_code")
    tradable = {str(code) for code in tradable_codes}
    signal_only = {str(code) for code in (signal_only_codes or set())}
    if not tradable:
        raise ValueError(f"universe has no approved tradable codes: {universe_id}")
    available = set(instruments["security_code"].astype(str))
    selected = tradable & available
    if not selected:
        raise ValueError(f"approved universe is absent from instrument master: {universe_id}")
    rows = []
    for code in sorted(selected | (signal_only & available)):
        rows.append(
            {
                "schema_version": SCHEMA_VERSION,
                "universe_id": universe_id,
                "security_code": code,
                "member_role": "signal_only" if code in signal_only else "tradable",
                "effective_from": pd.Timestamp(effective_from),
                "effective_to": pd.NaT,
                "source_evidence_id": source_evidence_id,
            }
        )
    return pd.DataFrame(rows)


def load_universe_definition(path: str | Path, universe_id: str) -> dict[str, Any]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if raw.get("schema_version") != "universe_registry/1.0":
        raise ValueError("unsupported universe registry schema")
    definitions = raw.get("universes", {})
    if universe_id not in definitions:
        raise KeyError(f"universe is not registered: {universe_id}")
    definition = definitions[universe_id]
    if not isinstance(definition, dict):
        raise ValueError(f"invalid universe definition: {universe_id}")
    tradable = {str(code) for code in definition.get("tradable_codes", [])}
    if not tradable:
        raise ValueError(f"universe has no tradable_codes: {universe_id}")
    return {
        "tradable_codes": tradable,
        "signal_only_codes": {str(code) for code in definition.get("signal_only_codes", [])},
        "source_evidence_id": str(definition.get("source_evidence_id", "")),
        "effective_from": str(definition.get("effective_from", "1900-01-01")),
    }


def validate_membership(frame: pd.DataFrame) -> None:
    required = {
        "schema_version",
        "universe_id",
        "security_code",
        "member_role",
        "effective_from",
        "source_evidence_id",
    }
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"universe membership missing columns: {missing}")
    if not frame["schema_version"].eq(SCHEMA_VERSION).all():
        raise ValueError("unsupported universe membership schema")
    if frame.duplicated(["universe_id", "security_code", "effective_from"]).any():
        raise ValueError("universe membership has duplicate effective rows")
    if not frame["member_role"].isin({"tradable", "signal_only", "defensive"}).all():
        raise ValueError("invalid universe membership role")
    start = normalize_trade_date(frame["effective_from"])
    end = (
        normalize_trade_date(frame["effective_to"])
        if "effective_to" in frame.columns
        else pd.Series(pd.NaT, index=frame.index)
    )
    if start.isna().any() or (end.notna() & end.le(start)).any():
        raise ValueError("invalid universe membership effective interval")


def membership_hash(frame: pd.DataFrame) -> str:
    validate_membership(frame)
    ordered = frame.copy()
    for column in ("effective_from", "effective_to"):
        if column in ordered:
            ordered[column] = ordered[column].astype(str)
    ordered = ordered.sort_values(["universe_id", "security_code", "effective_from"]).reset_index(
        drop=True
    )
    return hashlib.sha256(
        pd.util.hash_pandas_object(ordered, index=True).values.tobytes()
    ).hexdigest()


def write_membership(frame: pd.DataFrame, path: str | Path) -> str:
    from .export import atomic_write_parquet

    validate_membership(frame)
    target = Path(path)
    atomic_write_parquet(frame, target, index=False)
    return membership_hash(frame)
