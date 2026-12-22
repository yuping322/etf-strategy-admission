"""Content lock for separately distributed ETF strategy wheels."""

from __future__ import annotations

import warnings
import zipfile
from email.parser import Parser
from pathlib import Path
from typing import Any

import yaml

from ..core.hashing import sha256_file
from ..core.io import atomic_write_text

SCHEMA_VERSION = "etf_strategy_wheel_lock/1.0"


def write_strategy_wheels_lock(wheel_dir: Path, output: Path) -> Path:
    """Create a content lock file for a directory of strategy wheels."""
    wheels = sorted(wheel_dir.glob("*.whl"))
    if not wheels:
        raise ValueError(f"no wheels found under {wheel_dir}")
    entries = [_wheel_entry(path) for path in wheels]
    atomic_write_text(
        output,
        yaml.safe_dump({"schema_version": SCHEMA_VERSION, "wheels": entries}, sort_keys=False),
    )
    return output


def write_wheel_lock(wheel_dir: Path, output: Path) -> Path:
    """Deprecated alias for :func:`write_strategy_wheels_lock`."""
    warnings.warn(
        "dependency.wheel_lock.write_wheel_lock is deprecated; "
        "use write_strategy_wheels_lock instead",
        DeprecationWarning,
        stacklevel=2,
    )
    return write_strategy_wheels_lock(wheel_dir, output)


def verify_wheel_lock(path: Path, wheel_dir: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    issues: list[str] = []
    if not isinstance(raw, dict):
        return {
            "schema_version": None,
            "wheel_count": 0,
            "checked": [],
            "status": "BLOCK",
            "issues": ["wheel_lock_not_mapping"],
        }
    if raw.get("schema_version") != SCHEMA_VERSION:
        issues.append("unsupported_strategy_wheel_lock_schema")
    wheel_dir_resolved = wheel_dir.resolve()
    raw_wheels = raw.get("wheels", [])
    if not isinstance(raw_wheels, list):
        issues.append("wheel_entries_not_list")
        raw_wheels = []
    expected: dict[str, dict[str, Any]] = {}
    for item in raw_wheels:
        if not isinstance(item, dict):
            issues.append("wheel_entry_not_mapping")
            continue
        filename = item.get("filename")
        if not isinstance(filename, str) or not filename.strip():
            issues.append("wheel_filename_missing")
            continue
        if (
            Path(filename).name != filename
            or "/" in filename
            or "\\" in filename
            or filename in {".", ".."}
        ):
            issues.append(f"wheel_filename_invalid:{filename}")
            continue
        candidate = (wheel_dir_resolved / filename).resolve()
        if not candidate.is_relative_to(wheel_dir_resolved):
            issues.append(f"wheel_path_escape:{filename}")
            continue
        if filename in expected:
            issues.append(f"duplicate_wheel_filename:{filename}")
            continue
        expected[filename] = item
    actual_files = {item.name for item in wheel_dir_resolved.glob("*.whl")}
    if set(expected) != actual_files:
        issues.append("wheel_set_mismatch")
    checked: list[dict[str, Any]] = []
    for filename, item in sorted(expected.items()):
        wheel = (wheel_dir_resolved / filename).resolve()
        if not wheel.is_relative_to(wheel_dir_resolved):
            issues.append(f"wheel_path_escape:{filename}")
            continue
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
        "sha256": sha256_file(path),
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
    msg = Parser().parsestr(metadata)
    name = str(msg.get("Name", "") or "").strip()
    version = str(msg.get("Version", "") or "").strip()
    return (
        name,
        version,
        str(card.get("strategy_id", "")),
    )
