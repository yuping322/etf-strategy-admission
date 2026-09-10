"""Immutable run staging, publishing and manifest helpers."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_json(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def prepare_run(output_root: Path, run_id: str) -> tuple[Path, Path]:
    final = output_root / run_id
    staging = output_root / ".staging" / run_id
    if final.exists() or staging.exists():
        raise FileExistsError(f"run already exists: {run_id}")
    staging.mkdir(parents=True, exist_ok=False)
    return staging, final


def publish_run(staging: Path, final: Path) -> None:
    final.parent.mkdir(parents=True, exist_ok=True)
    os.replace(staging, final)


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.writing")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8"
    )
    os.replace(temporary, path)


def artifact_hashes(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        if path.name == "manifest.json":
            continue
        result[str(path.relative_to(root))] = sha256_file(path)
    return result


def base_manifest(run_id: str, mode: str, config_hash: str) -> dict[str, Any]:
    return {
        "schema_version": "etf_admission_manifest/1.0",
        "run_id": run_id,
        "mode": mode,
        "config_sha256": config_hash,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
