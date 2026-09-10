"""Immutable strategy-bundle registry lock and verification."""

from __future__ import annotations

import hashlib
import importlib.metadata
from pathlib import Path
from typing import Any

import tomllib
import yaml

from ..registry import RegisteredStrategy, StrategyRegistry

SCHEMA_VERSION = "etf_strategy_registry_lock/1.0"


def build_registry_lock(
    registry: StrategyRegistry,
    *,
    project_root: Path,
    include_fixtures: bool = False,
) -> dict[str, Any]:
    """Build a deterministic lock payload from discovered strategy bundles."""
    strategies = []
    for item in registry.list():
        if not include_fixtures and item.strategy_id.endswith("_fixture"):
            continue
        strategies.append(_strategy_entry(item, project_root))
    if not strategies:
        raise ValueError("registry lock would contain no strategies")
    strategies.sort(key=lambda value: (str(value["strategy_id"]), str(value["version"])))
    return {
        "schema_version": SCHEMA_VERSION,
        "project": "etf-strategy-admission",
        "strategies": strategies,
    }


def write_registry_lock(
    registry: StrategyRegistry,
    *,
    project_root: Path,
    output: Path,
    include_fixtures: bool = False,
) -> Path:
    payload = build_registry_lock(
        registry,
        project_root=project_root,
        include_fixtures=include_fixtures,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return output


def verify_registry_lock(
    path: Path,
    registry: StrategyRegistry,
    *,
    project_root: Path,
    include_fixtures: bool = False,
) -> dict[str, Any]:
    """Verify every locked card/profile/requirements hash and entrypoint."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    issues: list[str] = []
    if raw.get("schema_version") != SCHEMA_VERSION:
        issues.append("unsupported_registry_lock_schema")
    try:
        expected = build_registry_lock(
            registry,
            project_root=project_root,
            include_fixtures=include_fixtures,
        )
    except ValueError as exc:
        return {
            "schema_version": raw.get("schema_version"),
            "strategy_count": len(raw.get("strategies", []))
            if isinstance(raw.get("strategies"), list)
            else 0,
            "status": "BLOCK",
            "issues": [f"installed_registry:{exc}"],
        }
    actual = raw.get("strategies", [])
    if _normalize_entries(actual) != _normalize_entries(expected["strategies"]):
        expected_by_key = {
            (item["strategy_id"], item["version"]): item for item in expected["strategies"]
        }
        actual_by_key = {
            (item.get("strategy_id"), item.get("version")): item
            for item in actual
            if isinstance(item, dict)
        }
        for key in sorted(set(expected_by_key) | set(actual_by_key)):
            if _normalize_entry(expected_by_key.get(key)) != _normalize_entry(
                actual_by_key.get(key)
            ):
                issues.append(f"registry_entry_mismatch:{key[0]}/{key[1]}")
    return {
        "schema_version": raw.get("schema_version"),
        "strategy_count": len(actual) if isinstance(actual, list) else 0,
        "status": "PASS" if not issues else "BLOCK",
        "issues": issues,
    }


def _normalize_entries(entries: Any) -> list[dict[str, Any]]:
    if not isinstance(entries, list):
        return []
    return [_normalize_entry(entry) for entry in entries if isinstance(entry, dict)]


def _normalize_entry(entry: dict[str, Any] | None) -> dict[str, Any]:
    if entry is None:
        return {}
    # Source and installed registries necessarily have different resource
    # paths; identity, entrypoint, distribution and content hashes must match.
    return {key: value for key, value in entry.items() if key != "bundle"}


def _strategy_entry(item: RegisteredStrategy, project_root: Path) -> dict[str, Any]:
    card = item.card_path
    bundle = item.bundle_root or card.parent
    profiles = {
        path.stem: _sha256_file(path) for path in sorted((bundle / "profiles").glob("*.yaml"))
    }
    requirement = item.data_requirements_path
    package_name, package_version = _package_identity(bundle, item.strategy_entrypoint)
    module_hash = _strategy_module_hash(bundle, item.strategy_entrypoint)
    try:
        bundle_ref: str = str(bundle.relative_to(project_root))
    except ValueError:
        bundle_ref = str(bundle)
    return {
        "strategy_id": item.strategy_id,
        "version": item.version,
        "distribution": package_name,
        "distribution_version": package_version,
        "bundle": bundle_ref,
        "strategy_entrypoint": item.strategy_entrypoint,
        "strategy_module_sha256": module_hash,
        "card_sha256": _sha256_file(card),
        "profile_sha256": profiles,
        "data_requirements_sha256": _sha256_file(requirement)
        if requirement is not None and requirement.exists()
        else "",
    }


def _package_identity(bundle: Path, entrypoint: str = "") -> tuple[str, str]:
    path = bundle / "pyproject.toml"
    if not path.exists():
        module_name = entrypoint.split(":", 1)[0]
        distributions = importlib.metadata.packages_distributions().get(module_name, [])
        if distributions:
            name = distributions[0]
            try:
                return name, importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                pass
        return "", ""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    project = raw.get("project", {})
    return str(project.get("name", "")), str(project.get("version", ""))


def _strategy_module_hash(bundle: Path, entrypoint: str) -> str:
    module_name = entrypoint.split(":", 1)[0].rsplit(".", 1)[-1]
    if not module_name:
        return ""
    candidates = (bundle / f"{module_name}.py", bundle.parent / f"{module_name}.py")
    for candidate in candidates:
        if candidate.exists():
            return _sha256_file(candidate)
    return ""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
