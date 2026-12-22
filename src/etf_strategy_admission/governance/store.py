"""Shared immutable artifact persistence and checksum verification for governance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..artifacts import sha256_file, sha256_json, write_json
from ..core.hashing import sha256_file as file_sha256
from ..primitives import load_strict_json

_file_sha256 = file_sha256


def persist_immutable_artifact(
    payload: dict[str, Any],
    root: Path,
    prefix: str,
    identity: dict[str, Any],
    *,
    conflict_label: str = "governance",
    ignore_fields: tuple[str, ...] = ("created_at",),
) -> Path:
    """Atomically persist a content-addressed governance artifact with immutability check.

    If the target artifact already exists, its canonical checksum (excluding
    ``ignore_fields``) is verified against ``payload``.  Identical payloads are
    idempotent; conflicting payloads raise :class:`FileExistsError`.
    """
    artifact_id = sha256_json(identity)[:20]
    path = root / f"{prefix}_id={artifact_id}" / f"{prefix}.json"
    if path.exists():
        existing = load_strict_json(path)
        comparable_existing = {
            key: value for key, value in existing.items() if key not in ignore_fields
        }
        comparable_payload = {
            key: value for key, value in payload.items() if key not in ignore_fields
        }
        if sha256_json(comparable_existing) != sha256_json(comparable_payload):
            raise FileExistsError(f"immutable {conflict_label} artifact conflict: {path}")
        return path
    write_json(path, payload)
    return path


def _persist(
    payload: dict[str, Any],
    root: Path,
    prefix: str,
    identity: dict[str, Any],
    *,
    conflict_label: str = "governance",
) -> Path:
    return persist_immutable_artifact(
        payload,
        root,
        prefix,
        identity,
        conflict_label=conflict_label,
    )


def load_json_artifact(path: Path) -> dict[str, Any]:
    """Load a strict JSON governance artifact."""
    return load_strict_json(path)


__all__ = [
    "_file_sha256",
    "_persist",
    "file_sha256",
    "load_json_artifact",
    "persist_immutable_artifact",
    "sha256_file",
    "sha256_json",
    "write_json",
]
