"""Verify immutable references to the upstream JK2BT strategy sources.

The admission project intentionally does not copy the upstream scripts into a
strategy bundle.  This manifest records which source file was used as the
research reference, its SHA256, and the claims that still require a separate
equivalence review.  Verification is therefore content-addressed and
fail-closed, while remaining portable across machines through ``--source-root``.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = "jk2bt_strategy_source_evidence/1.0"


def load_source_evidence(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("source evidence manifest must be a mapping")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"unsupported source evidence schema: {raw.get('schema_version')!r}")
    sources = raw.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("source evidence manifest must contain sources")
    return raw


def verify_source_evidence(
    path: Path,
    *,
    source_root: Path,
    strategy_id: str | None = None,
) -> dict[str, Any]:
    """Verify source existence, SHA256 and manifest identity.

    ``equivalence_status`` is reported but is deliberately not treated as a
    cryptographic fact: a matching hash proves the reference file is unchanged,
    not that the reimplemented strategy is behaviourally equivalent.
    """
    raw = load_source_evidence(path)
    issues: list[str] = []
    checked: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw["sources"]:
        if not isinstance(item, dict):
            issues.append("source_entry_not_mapping")
            continue
        evidence_id = str(item.get("evidence_id", ""))
        if not evidence_id:
            issues.append("source_entry_missing_evidence_id")
            continue
        if evidence_id in seen_ids:
            issues.append(f"duplicate_evidence_id:{evidence_id}")
        seen_ids.add(evidence_id)
        strategy_ids = item.get("strategy_ids", [])
        if not isinstance(strategy_ids, list) or not strategy_ids:
            issues.append(f"source_entry_missing_strategy_ids:{evidence_id}")
        if strategy_id is not None and strategy_id not in strategy_ids:
            continue
        relative_path = str(item.get("relative_path", ""))
        expected_hash = str(item.get("sha256", ""))
        if not relative_path or not expected_hash:
            issues.append(f"source_entry_missing_path_or_hash:{evidence_id}")
            continue
        resolved = (source_root / relative_path).resolve()
        try:
            resolved.relative_to(source_root.resolve())
        except ValueError:
            issues.append(f"source_path_escapes_root:{evidence_id}")
            continue
        if not resolved.exists():
            issues.append(f"source_missing:{evidence_id}:{relative_path}")
            continue
        actual_hash = _sha256_file(resolved)
        status = "PASS" if actual_hash == expected_hash else "BLOCK"
        if status == "BLOCK":
            issues.append(f"source_hash_mismatch:{evidence_id}")
        checked.append(
            {
                "evidence_id": evidence_id,
                "strategy_ids": strategy_ids,
                "relative_path": relative_path,
                "sha256": actual_hash,
                "expected_sha256": expected_hash,
                "equivalence_status": str(item.get("equivalence_status", "pending")),
                "status": status,
            }
        )
    if strategy_id is not None and not checked:
        issues.append(f"strategy_source_evidence_missing:{strategy_id}")
    return {
        "schema_version": raw.get("schema_version"),
        "source_project": raw.get("source_project", ""),
        "strategy_id": strategy_id,
        "checked": checked,
        "status": "PASS" if not issues else "BLOCK",
        "issues": issues,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
