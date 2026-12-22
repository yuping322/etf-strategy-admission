#!/usr/bin/env python3
"""Compute and verify deterministic ETF runtime release hashes."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

CONFIG_SCHEMA_SPECS: tuple[tuple[str, str, str], ...] = (
    ("xshg_calendar_overrides.yaml", "xshg_calendar_overrides/1.0", "calendar_overrides"),
    ("period_spec.yaml", "etf_period_spec/1.0", "period_spec"),
    ("source_locks.yaml", "source_locks/1.0", "source_locks"),
    ("instrument_catalog.yaml", "instrument_catalog/1.0", "instrument_catalog"),
    ("instrument_macro_buckets.yaml", "instrument_macro_buckets/1.0", "instrument_macro_buckets"),
    ("portfolio_policy.yaml", "portfolio_policy/1.0", "portfolio_policy"),
    ("portfolio_policy_combo_a.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_a"),
    ("portfolio_policy_combo_b.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_b"),
    ("portfolio_policy_combo_c.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_c"),
    ("portfolio_policy_combo_d.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_d"),
    ("portfolio_policy_combo_e.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_e"),
    ("portfolio_policy_combo_f.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_f"),
    ("portfolio_policy_combo_g.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_g"),
    ("portfolio_policy_combo_h.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_h"),
    ("portfolio_policy_combo_i.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_i"),
    ("portfolio_policy_combo_j.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_j"),
    ("portfolio_policy_combo_k.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_k"),
    ("portfolio_policy_combo_l.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_l"),
    ("portfolio_policy_combo_m.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_m"),
    ("portfolio_policy_combo_n.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_n"),
    ("portfolio_policy_combo_o.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_o"),
    ("portfolio_policy_combo_p.yaml", "portfolio_policy/1.0", "portfolio_policy_combo_p"),
    ("data_sources.yaml", "etf_data_sources/1.0", "data_sources"),
    ("data_catalog.yaml", "etf_data_catalog/1.0", "data_catalog"),
    ("universe_memberships.yaml", "universe_registry/1.0", "universe_memberships"),
    ("daily_paper.yaml", "etf_daily_paper/1.0", "daily_paper"),
    ("personal_forward.yaml", "etf_daily_paper/1.0", "personal_forward"),
)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")


def _load_strict_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)


def _config_dir(root: Path) -> Path:
    """Resolve config directory for both built releases (source/config) and source checkouts."""
    source_cfg = root / "source" / "config"
    if source_cfg.is_dir():
        return source_cfg
    return root / "config"


def release_hash(root: Path) -> str:
    digest = hashlib.sha256()
    files = sorted(
        path
        for path in root.rglob("*")
        if path.is_file()
        and "venv" not in path.relative_to(root).parts
        and path.name != "release_manifest.json"
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
    )
    for path in files:
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        content = path.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _config_file_digest(cfg_dir: Path, filename: str, expected_schema: str) -> str | None:
    path = cfg_dir / filename
    if not path.is_file():
        return None
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return "INVALID_SCHEMA"
    if not isinstance(raw, dict) or raw.get("schema_version") != expected_schema:
        return "INVALID_SCHEMA"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _calendar_override_digest(root: Path) -> str | None:
    return _config_file_digest(
        _config_dir(root),
        "xshg_calendar_overrides.yaml",
        "xshg_calendar_overrides/1.0",
    )


def config_digests(root: Path) -> dict[str, str]:
    """Return valid SHA-256 digests for all recognized config files present under root."""
    cfg_dir = _config_dir(root)
    out: dict[str, str] = {}
    for filename, expected_schema, key_prefix in CONFIG_SCHEMA_SPECS:
        digest = _config_file_digest(cfg_dir, filename, expected_schema)
        if digest is not None and digest != "INVALID_SCHEMA":
            out[f"{key_prefix}_sha256"] = digest
    return out


def verify(root: Path) -> dict[str, object]:
    manifest_path = root / "release_manifest.json"
    if not manifest_path.exists():
        return {"status": "BLOCK", "issues": ["release_manifest_missing"]}
    try:
        raw = _load_strict_json(manifest_path)
    except (OSError, ValueError, json.JSONDecodeError):
        return {"status": "BLOCK", "issues": ["release_manifest_invalid_json"]}
    if not isinstance(raw, dict):
        return {"status": "BLOCK", "issues": ["release_manifest_not_object"]}
    actual = release_hash(root)
    expected = str(raw.get("release_sha256", ""))
    issues: list[str] = [] if actual == expected else ["release_sha256_mismatch"]
    cfg_dir = _config_dir(root)
    result: dict[str, object] = {
        "status": "PASS" if not issues else "BLOCK",
        "release_id": raw.get("release_id", ""),
        "expected_sha256": expected,
        "actual_sha256": actual,
        "config_dir": cfg_dir.relative_to(root).as_posix() if cfg_dir.is_dir() else "config",
        "issues": issues,
    }
    for filename, expected_schema, key_prefix in CONFIG_SCHEMA_SPECS:
        digest = _config_file_digest(cfg_dir, filename, expected_schema)
        digest_key = f"{key_prefix}_sha256"
        if digest == "INVALID_SCHEMA":
            issues.append(f"{key_prefix}_invalid_schema")
        elif digest is not None:
            result[digest_key] = digest
        if digest_key in raw:
            expected_digest = raw.get(digest_key)
            if (
                not isinstance(expected_digest, str)
                or not expected_digest
                or digest != expected_digest
            ):
                issues.append(f"{key_prefix}_sha256_mismatch")
    result["status"] = "PASS" if not issues else "BLOCK"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["hash", "verify", "digests"])
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    resolved = args.root.resolve()
    if args.command == "hash":
        print(release_hash(resolved))
        return
    if args.command == "digests":
        print(json.dumps(config_digests(resolved), indent=2, sort_keys=True, allow_nan=False))
        return
    receipt = verify(resolved)
    print(json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False))
    raise SystemExit(0 if receipt["status"] == "PASS" else 1)


if __name__ == "__main__":
    main()
