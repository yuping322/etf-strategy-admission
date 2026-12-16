"""Idempotent paper session persistence."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

import pandas as pd


def _hash_frame(frame: pd.DataFrame) -> str:
    if frame.empty:
        return hashlib.sha256(b"empty").hexdigest()
    # Parquet engines may round-trip the same timestamp with different units
    # (for example ``datetime64[s]`` versus ``datetime64[ms]``).  Hash a
    # canonical textual representation so an immutable paper artifact remains
    # idempotent after persistence and replay.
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
        canonical.sort_index(axis=1).sort_values(list(canonical.columns)).reset_index(drop=True)
    )
    return hashlib.sha256(
        pd.util.hash_pandas_object(ordered, index=True).to_numpy().tobytes()
    ).hexdigest()


def write_paper_session(
    book_root: Path,
    *,
    trade_date: str,
    strategy_id: str,
    strategy_version: str,
    intent: pd.DataFrame,
    planned_orders: pd.DataFrame,
    config_sha256: str,
) -> Path:
    """Write a frozen paper session; same hash is idempotent, other hash conflicts."""
    session = book_root / f"strategy_id={strategy_id}" / f"trade_date={trade_date}"
    manifest = {
        "schema_version": "paper_session/1.0",
        "trade_date": trade_date,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "config_sha256": config_sha256,
        "intent_sha256": _hash_frame(intent),
        "planned_orders_sha256": _hash_frame(planned_orders),
    }
    manifest_hash = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    manifest["session_sha256"] = manifest_hash
    if session.exists():
        existing_path = session / "manifest.json"
        existing = (
            json.loads(existing_path.read_text(encoding="utf-8")) if existing_path.exists() else {}
        )
        if existing.get("session_sha256") == manifest_hash:
            return session
        raise FileExistsError(f"paper session hash conflict: {session}")
    staging = (
        book_root
        / ".staging"
        / f"{strategy_id}_{trade_date}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    )
    staging.mkdir(parents=True, exist_ok=False)
    try:
        intent.to_parquet(staging / "target_portfolio_intent.parquet", index=False)
        planned_orders.to_parquet(staging / "planned_orders.parquet", index=False)
        temporary = staging / f".manifest.json.{uuid.uuid4().hex[:8]}.writing"
        temporary.write_text(
            json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8"
        )
        os.replace(temporary, staging / "manifest.json")
        session.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging, session)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return session
