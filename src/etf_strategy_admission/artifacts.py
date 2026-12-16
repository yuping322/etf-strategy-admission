"""Immutable run staging, publishing and manifest helpers."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .primitives import atomic_write_text, ensure_relative_path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_json(payload: Any) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, default=str, ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def prepare_run(output_root: Path, run_id: str) -> tuple[Path, Path]:
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError(f"invalid run_id: {run_id!r}")
    if run_id in {".", ".."} or "/" in run_id or "\\" in run_id:
        raise ValueError(f"invalid run_id: {run_id!r}")
    root_resolved = Path(output_root).resolve()
    final = ensure_relative_path(root_resolved, run_id)
    staging_root = ensure_relative_path(root_resolved, ".staging")
    staging = ensure_relative_path(staging_root, run_id)
    if final == root_resolved or staging == staging_root:
        raise ValueError(f"invalid run_id: {run_id!r}")
    if final.exists() or staging.exists():
        raise FileExistsError(f"run already exists: {run_id}")
    staging.mkdir(parents=True, exist_ok=False)
    return staging, final


def publish_run(staging: Path, final: Path) -> None:
    final.parent.mkdir(parents=True, exist_ok=True)
    os.replace(staging, final)


def write_json(path: Path, payload: dict[str, Any]) -> None:
    serialized = json.dumps(
        payload, indent=2, sort_keys=True, default=str, ensure_ascii=False, allow_nan=False
    )
    atomic_write_text(path, serialized)


def artifact_hashes(root: Path) -> dict[str, str]:
    root_resolved = Path(root).resolve()
    result: dict[str, str] = {}
    for path in sorted(item for item in root_resolved.rglob("*") if item.is_file()):
        if path.name == "manifest.json":
            continue
        safe_path = ensure_relative_path(root_resolved, path)
        result[str(safe_path.relative_to(root_resolved))] = sha256_file(safe_path)
    return result


def base_manifest(run_id: str, mode: str, config_hash: str) -> dict[str, Any]:
    return {
        "schema_version": "etf_admission_manifest/1.0",
        "run_id": run_id,
        "mode": mode,
        "config_sha256": config_hash,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
