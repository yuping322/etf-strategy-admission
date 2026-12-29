#!/usr/bin/env python3
"""Compute and verify deterministic ETF runtime release hashes."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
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
    ("daily_paper_combo_a.yaml", "etf_daily_paper/1.0", "daily_paper_combo_a"),
    ("daily_paper_combo_b.yaml", "etf_daily_paper/1.0", "daily_paper_combo_b"),
    ("daily_paper_combo_c.yaml", "etf_daily_paper/1.0", "daily_paper_combo_c"),
    ("daily_paper_combo_d.yaml", "etf_daily_paper/1.0", "daily_paper_combo_d"),
    ("daily_paper_combo_e.yaml", "etf_daily_paper/1.0", "daily_paper_combo_e"),
    ("daily_paper_combo_f.yaml", "etf_daily_paper/1.0", "daily_paper_combo_f"),
    ("daily_paper_combo_g.yaml", "etf_daily_paper/1.0", "daily_paper_combo_g"),
    ("daily_paper_combo_h.yaml", "etf_daily_paper/1.0", "daily_paper_combo_h"),
    ("daily_paper_combo_i.yaml", "etf_daily_paper/1.0", "daily_paper_combo_i"),
    ("daily_paper_combo_j.yaml", "etf_daily_paper/1.0", "daily_paper_combo_j"),
    ("daily_paper_combo_k.yaml", "etf_daily_paper/1.0", "daily_paper_combo_k"),
    ("daily_paper_combo_l.yaml", "etf_daily_paper/1.0", "daily_paper_combo_l"),
    ("daily_paper_combo_m.yaml", "etf_daily_paper/1.0", "daily_paper_combo_m"),
    ("daily_paper_combo_n.yaml", "etf_daily_paper/1.0", "daily_paper_combo_n"),
    ("daily_paper_combo_o.yaml", "etf_daily_paper/1.0", "daily_paper_combo_o"),
    ("daily_paper_combo_p.yaml", "etf_daily_paper/1.0", "daily_paper_combo_p"),
    ("personal_forward.yaml", "etf_daily_paper/1.0", "personal_forward"),
    ("redteam_policy.yaml", "etf_redteam_policy/1.0", "redteam_policy"),
)

COMBO_LETTERS: tuple[str, ...] = tuple("abcdefghijklmnop")
_DAILY_COMBO_RE = re.compile(r"^daily_paper_combo_([a-z0-9_]+)\.yaml$")
_POLICY_COMBO_RE = re.compile(r"^portfolio_policy_combo_([a-z0-9_]+)\.yaml$")


def _discover_combo_ids(cfg_dir: Path) -> tuple[str, ...]:
    """Return sorted combo suffixes present in cfg_dir unioned with COMBO_LETTERS."""
    found: set[str] = set(COMBO_LETTERS)
    if cfg_dir.is_dir():
        for path in cfg_dir.iterdir():
            if not path.is_file():
                continue
            m = _DAILY_COMBO_RE.match(path.name) or _POLICY_COMBO_RE.match(path.name)
            if m:
                found.add(m.group(1))
    return tuple(sorted(found))


def _iter_config_schema_specs(cfg_dir: Path) -> tuple[tuple[str, str, str], ...]:
    """Return static CONFIG_SCHEMA_SPECS plus any dynamically discovered combo configs."""
    specs = list(CONFIG_SCHEMA_SPECS)
    seen = {filename for filename, _, _ in specs}
    for combo_id in _discover_combo_ids(cfg_dir):
        policy_name = f"portfolio_policy_combo_{combo_id}.yaml"
        if policy_name not in seen:
            specs.append(
                (policy_name, "portfolio_policy/1.0", f"portfolio_policy_combo_{combo_id}")
            )
            seen.add(policy_name)
        daily_name = f"daily_paper_combo_{combo_id}.yaml"
        if daily_name not in seen:
            specs.append((daily_name, "etf_daily_paper/1.0", f"daily_paper_combo_{combo_id}"))
            seen.add(daily_name)
    for name, schema in (("books", "forward_books"), ("experiment", "forward_experiment")):
        filename = f"forward/{name}.yaml"
        if (cfg_dir / filename).is_file():
            specs.append((filename, f"{schema}/1.0", f"forward_{name}"))
    return tuple(specs)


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
    if not root.is_dir():
        raise FileNotFoundError(f"release root directory does not exist: {root}")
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
    for filename, expected_schema, key_prefix in _iter_config_schema_specs(cfg_dir):
        digest = _config_file_digest(cfg_dir, filename, expected_schema)
        if digest is not None and digest != "INVALID_SCHEMA":
            out[f"{key_prefix}_sha256"] = digest
    return out


def check_combo_policy_consistency(root: Path) -> list[str]:
    """Verify each daily_paper_combo_<x>.yaml matches portfolio_policy_combo_<x>.yaml."""
    cfg_dir = _config_dir(root)
    issues: list[str] = []
    for letter in _discover_combo_ids(cfg_dir):
        daily_path = cfg_dir / f"daily_paper_combo_{letter}.yaml"
        policy_path = cfg_dir / f"portfolio_policy_combo_{letter}.yaml"
        daily_exists = daily_path.is_file()
        policy_exists = policy_path.is_file()
        if not daily_exists and not policy_exists:
            continue
        if daily_exists != policy_exists:
            issues.append(f"combo_{letter}_policy_pair_missing")
            continue
        try:
            daily_raw = yaml.safe_load(daily_path.read_text(encoding="utf-8")) or {}
            policy_raw = yaml.safe_load(policy_path.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            issues.append(f"combo_{letter}_policy_invalid_yaml")
            continue
        if not isinstance(daily_raw, dict) or not isinstance(policy_raw, dict):
            issues.append(f"combo_{letter}_policy_invalid_yaml")
            continue
        if daily_raw.get("portfolio_policy") != policy_path.name:
            issues.append(f"combo_{letter}_policy_ref_mismatch")
        daily_entries = daily_raw.get("strategies")
        policy_entries = policy_raw.get("strategy_weights")
        if not isinstance(daily_entries, list) or not isinstance(policy_entries, list):
            issues.append(f"combo_{letter}_policy_entries_invalid")
            continue
        daily_map: dict[tuple[str, str], float] = {}
        policy_map: dict[tuple[str, str], float] = {}
        invalid = False
        for item in daily_entries:
            if not isinstance(item, dict):
                invalid = True
                break
            sid = item.get("strategy_id")
            ver = item.get("version")
            alloc = item.get("allocation")
            if (
                not isinstance(sid, str)
                or not isinstance(ver, str)
                or isinstance(alloc, bool)
                or not isinstance(alloc, (int, float))
                or not math.isfinite(float(alloc))
            ):
                invalid = True
                break
            key = (sid, ver)
            if key in daily_map:
                invalid = True
                break
            daily_map[key] = float(alloc)
        if not invalid:
            for item in policy_entries:
                if not isinstance(item, dict):
                    invalid = True
                    break
                sid = item.get("strategy_id")
                ver = item.get("version")
                weight = item.get("weight")
                if (
                    not isinstance(sid, str)
                    or not isinstance(ver, str)
                    or isinstance(weight, bool)
                    or not isinstance(weight, (int, float))
                    or not math.isfinite(float(weight))
                ):
                    invalid = True
                    break
                key = (sid, ver)
                if key in policy_map:
                    invalid = True
                    break
                policy_map[key] = float(weight)
        if invalid:
            issues.append(f"combo_{letter}_policy_entries_invalid")
            continue
        if set(daily_map.keys()) != set(policy_map.keys()):
            issues.append(f"combo_{letter}_policy_strategies_mismatch")
            continue
        for key, alloc_val in daily_map.items():
            if abs(alloc_val - policy_map[key]) > 1e-9:
                issues.append(f"combo_{letter}_policy_weights_mismatch")
                break
    return issues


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
    if actual == hashlib.sha256(b"").hexdigest():
        issues.append("release_empty")
    cfg_dir = _config_dir(root)
    result: dict[str, object] = {
        "status": "PASS" if not issues else "BLOCK",
        "release_id": raw.get("release_id", ""),
        "expected_sha256": expected,
        "actual_sha256": actual,
        "config_dir": cfg_dir.relative_to(root).as_posix() if cfg_dir.is_dir() else "config",
        "issues": issues,
    }
    expected_digest_keys: set[str] = set()
    for filename, expected_schema, key_prefix in _iter_config_schema_specs(cfg_dir):
        digest = _config_file_digest(cfg_dir, filename, expected_schema)
        digest_key = f"{key_prefix}_sha256"
        if digest == "INVALID_SCHEMA":
            issues.append(f"{key_prefix}_invalid_schema")
        elif digest is not None:
            result[digest_key] = digest
            expected_digest_keys.add(digest_key)
            if digest_key not in raw:
                issues.append(f"{key_prefix}_sha256_missing")
        if digest_key in raw:
            expected_digest = raw.get(digest_key)
            if (
                not isinstance(expected_digest, str)
                or not expected_digest
                or digest != expected_digest
            ):
                issues.append(f"{key_prefix}_sha256_mismatch")
    for raw_key in sorted(raw):
        if (
            isinstance(raw_key, str)
            and raw_key.endswith("_sha256")
            and raw_key != "release_sha256"
            and raw_key not in expected_digest_keys
            and f"{raw_key}_mismatch" not in issues
        ):
            issues.append(f"{raw_key}_unexpected")
    issues.extend(check_combo_policy_consistency(root))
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
