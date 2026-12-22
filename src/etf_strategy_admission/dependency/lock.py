"""Verify that the optional analysis_v2 dependency is frozen before production."""

from __future__ import annotations

import importlib.metadata
import warnings
import zipfile
from dataclasses import dataclass
from email.parser import Parser
from pathlib import Path
from typing import Any

import yaml

from ..core.hashing import sha256_file
from ..core.io import atomic_write_text


@dataclass(frozen=True)
class DependencyLock:
    package: str
    version: str
    artifact_sha256: str
    api_contract: str
    source_commit: str
    status: str
    path: Path

    @property
    def is_pending(self) -> bool:
        return (
            self.status != "locked"
            or self.version == "pending"
            or self.artifact_sha256 == "pending"
            or not self.source_commit
        )


def load_lock(path: str | Path) -> DependencyLock:
    lock_path = Path(path)
    raw = yaml.safe_load(lock_path.read_text(encoding="utf-8")) or {}
    if raw.get("schema_version") != "analysis_v2_dependency_lock/1.0":
        raise ValueError("unsupported analysis_v2 dependency lock schema")
    return DependencyLock(
        package=str(raw.get("package", "analysis_v2")),
        version=str(raw.get("version", "pending")),
        artifact_sha256=str(raw.get("artifact_sha256", "pending")),
        api_contract=str(raw.get("api_contract", "")),
        source_commit=str(raw.get("source_commit", "")),
        status=str(raw.get("status", "pending")),
        path=lock_path,
    )


def verify_installed_release(
    lock: DependencyLock,
    *,
    artifact_path: str | Path | None = None,
    require_locked: bool = True,
) -> dict[str, Any]:
    """Return a verification receipt, failing closed for a pending lock."""
    issues: list[str] = []
    try:
        installed_version = importlib.metadata.version(lock.package)
    except importlib.metadata.PackageNotFoundError:
        installed_version = None
        issues.append("package_not_installed")
    if require_locked and lock.is_pending:
        issues.append("dependency_lock_pending")
    if (
        installed_version is not None
        and lock.version != "pending"
        and installed_version != lock.version
    ):
        issues.append(f"version_mismatch:{installed_version}!={lock.version}")
    artifact_sha = None
    if artifact_path is not None:
        artifact_sha = sha256_file(Path(artifact_path))
        if lock.artifact_sha256 != "pending" and artifact_sha != lock.artifact_sha256:
            issues.append("artifact_hash_mismatch")
    return {
        "package": lock.package,
        "locked_version": lock.version,
        "installed_version": installed_version,
        "artifact_sha256": artifact_sha or lock.artifact_sha256,
        "api_contract": lock.api_contract,
        "source_commit": lock.source_commit,
        "status": "PASS" if not issues else "BLOCK",
        "issues": issues,
    }


def write_analysis_v2_wheel_lock(
    artifact_path: str | Path,
    output_path: str | Path,
    *,
    package: str = "analysis_v2",
    api_contract: str = "analysis_v2_public_api/1.0",
    source_commit: str = "",
) -> Path:
    """Create a reviewed lock file from an analysis_v2 wheel without installing it."""
    artifact = Path(artifact_path)
    if artifact.suffix != ".whl":
        raise ValueError("artifact must be a .whl file")
    version = _wheel_version(artifact, package)
    payload = {
        "schema_version": "analysis_v2_dependency_lock/1.0",
        "package": package,
        "distribution": "wheel",
        "version": version,
        "artifact_sha256": sha256_file(artifact),
        "api_contract": api_contract,
        "source_commit": source_commit,
        "status": "locked",
        "notes": [
            "Generated from a reviewed wheel; run dependency-verify before admission.",
        ],
    }
    destination = Path(output_path)
    atomic_write_text(destination, yaml.safe_dump(payload, sort_keys=False))
    return destination


def write_wheel_lock(
    artifact_path: str | Path,
    output_path: str | Path,
    *,
    package: str = "analysis_v2",
    api_contract: str = "analysis_v2_public_api/1.0",
    source_commit: str = "",
) -> Path:
    """Deprecated alias for :func:`write_analysis_v2_wheel_lock`."""
    warnings.warn(
        "dependency.lock.write_wheel_lock is deprecated; "
        "use write_analysis_v2_wheel_lock instead",
        DeprecationWarning,
        stacklevel=2,
    )
    return write_analysis_v2_wheel_lock(
        artifact_path,
        output_path,
        package=package,
        api_contract=api_contract,
        source_commit=source_commit,
    )


def _wheel_version(path: Path, package: str) -> str:
    normalized = package.replace("-", "_").lower()
    with zipfile.ZipFile(path) as archive:
        metadata_paths = [
            name
            for name in archive.namelist()
            if name.endswith("/METADATA") and normalized in name.split("/")[0].lower()
        ]
        if not metadata_paths:
            raise ValueError(f"wheel metadata for {package} not found")
        metadata = archive.read(metadata_paths[0]).decode("utf-8")
    msg = Parser().parsestr(metadata)
    version = str(msg.get("Version", "") or "").strip()
    if version:
        return version
    raise ValueError(f"wheel version for {package} not found")
