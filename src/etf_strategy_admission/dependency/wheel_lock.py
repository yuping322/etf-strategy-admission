"""Content lock for separately distributed ETF strategy wheels."""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = "etf_strategy_wheel_lock/1.0"


def write_wheel_lock(wheel_dir: Path, output: Path) -> Path:
    wheels = sorted(wheel_dir.glob("*.whl"))
    if not wheels:
        raise ValueError(f"no wheels found under {wheel_dir}")
    entries = [_wheel_entry(path) for path in wheels]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        yaml.safe_dump({"schema_version": SCHEMA_VERSION, "wheels": entries}, sort_keys=False),
        encoding="utf-8",
    )
    return output


def verify_wheel_lock(path: Path, wheel_dir: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    issues: list[str] = []
    if raw.get("schema_version") != SCHEMA_VERSION:
        issues.append("unsupported_strategy_wheel_lock_schema")
    expected = {
        str(item.get("filename")): item for item in raw.get("wheels", []) if isinstance(item, dict)
    }
    actual_files = {item.name for item in wheel_dir.glob("*.whl")}
    if set(expected) != actual_files:
        issues.append("wheel_set_mismatch")
    checked: list[dict[str, Any]] = []
    for filename, item in sorted(expected.items()):
        wheel = wheel_dir / filename
        if not wheel.exists():
            continue
        actual = _wheel_entry(wheel)
        if any(actual.get(key) != item.get(key) for key in ("sha256", "distribution", "version")):
            issues.append(f"wheel_mismatch:{filename}")
        checked.append(actual)
    return {
        "schema_version": raw.get("schema_version"),
        "wheel_count": len(checked),
        "checked": checked,
        "status": "PASS" if not issues else "BLOCK",
        "issues": issues,
    }


def _wheel_entry(path: Path) -> dict[str, str]:
    distribution, version, strategy_id = _wheel_metadata(path)
    return {
        "filename": path.name,
        "distribution": distribution,
        "version": version,
        "strategy_id": strategy_id,
        "sha256": _sha256_file(path),
    }


def _wheel_metadata(path: Path) -> tuple[str, str, str]:
    with zipfile.ZipFile(path) as archive:
        metadata_name = next(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata = archive.read(metadata_name).decode("utf-8")
        card_name = min(
            (name for name in archive.namelist() if name.endswith("strategy.yaml")),
            key=lambda name: len(Path(name).parts),
        )
        card = yaml.safe_load(archive.read(card_name).decode("utf-8")) or {}
    fields = {
        line.split(":", 1)[0].lower(): line.split(":", 1)[1].strip()
        for line in metadata.splitlines()
        if ":" in line
    }
    return (
        str(fields.get("name", "")),
        str(fields.get("version", "")),
        str(card.get("strategy_id", "")),
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
