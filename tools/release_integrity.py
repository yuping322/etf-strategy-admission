#!/usr/bin/env python3
"""Compute and verify deterministic ETF runtime release hashes."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import yaml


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


def _calendar_override_digest(root: Path) -> str | None:
    override_path = root / "config" / "xshg_calendar_overrides.yaml"
    if not override_path.is_file():
        return None
    raw = yaml.safe_load(override_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != "xshg_calendar_overrides/1.0":
        return "INVALID_SCHEMA"
    return hashlib.sha256(override_path.read_bytes()).hexdigest()


def verify(root: Path) -> dict[str, object]:
    manifest_path = root / "release_manifest.json"
    if not manifest_path.exists():
        return {"status": "BLOCK", "issues": ["release_manifest_missing"]}
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual = release_hash(root)
    expected = str(raw.get("release_sha256", ""))
    issues: list[str] = [] if actual == expected else ["release_sha256_mismatch"]
    cal_digest = _calendar_override_digest(root)
    if cal_digest == "INVALID_SCHEMA":
        issues.append("calendar_overrides_invalid_schema")
    expected_cal = raw.get("calendar_overrides_sha256")
    if expected_cal and cal_digest != str(expected_cal):
        issues.append("calendar_overrides_sha256_mismatch")
    result: dict[str, object] = {
        "status": "PASS" if not issues else "BLOCK",
        "release_id": raw.get("release_id", ""),
        "expected_sha256": expected,
        "actual_sha256": actual,
        "issues": issues,
    }
    if cal_digest is not None:
        result["calendar_overrides_sha256"] = cal_digest
    period_spec = root / "config" / "period_spec.yaml"
    if period_spec.is_file():
        ps_raw = yaml.safe_load(period_spec.read_text(encoding="utf-8")) or {}
        if not isinstance(ps_raw, dict) or ps_raw.get("schema_version") != "etf_period_spec/1.0":
            issues.append("period_spec_invalid_schema")
        ps_digest = hashlib.sha256(period_spec.read_bytes()).hexdigest()
        result["period_spec_sha256"] = ps_digest
        if raw.get("period_spec_sha256") and str(raw["period_spec_sha256"]) != ps_digest:
            issues.append("period_spec_sha256_mismatch")
    source_locks = root / "config" / "source_locks.yaml"
    if source_locks.is_file():
        sl_raw = yaml.safe_load(source_locks.read_text(encoding="utf-8")) or {}
        if not isinstance(sl_raw, dict) or sl_raw.get("schema_version") != "source_locks/1.0":
            issues.append("source_locks_invalid_schema")
        sl_digest = hashlib.sha256(source_locks.read_bytes()).hexdigest()
        result["source_locks_sha256"] = sl_digest
        if raw.get("source_locks_sha256") and str(raw["source_locks_sha256"]) != sl_digest:
            issues.append("source_locks_sha256_mismatch")
    result["status"] = "PASS" if not issues else "BLOCK"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["hash", "verify"])
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.command == "hash":
        print(release_hash(args.root.resolve()))
        return
    receipt = verify(args.root.resolve())
    print(json.dumps(receipt, indent=2, sort_keys=True))
    raise SystemExit(0 if receipt["status"] == "PASS" else 1)


if __name__ == "__main__":
    main()
