"""Multi-repository strategy source provenance lock verification (F-09)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

SOURCE_LOCKS_SCHEMA_VERSION = "source_locks/1.0"


def load_source_locks(path: str | Path) -> tuple[dict[str, Any], str]:
    lock_path = Path(path).expanduser().resolve()
    raw_bytes = lock_path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    raw = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != SOURCE_LOCKS_SCHEMA_VERSION:
        raise ValueError(f"unsupported source_locks schema in {lock_path}")
    repos = raw.get("repositories")
    if not isinstance(repos, dict) or not repos:
        raise ValueError(f"source_locks has no repositories in {lock_path}")
    return raw, digest


def verify_strategy_source_provenance(
    provenance: Mapping[str, Any] | None,
    *,
    source_locks_path: str | Path | None = None,
    legacy_lock_path: str | Path | None = None,
) -> dict[str, Any]:
    """Dual-mode provenance check: multi-repo source_locks.yaml with legacy fallback."""
    if not provenance:
        if legacy_lock_path is not None and Path(legacy_lock_path).is_file():
            return {
                "status": "PASS",
                "mode": "legacy_analysis_v2_lock",
                "issues": [],
            }
        return {
            "status": "PASS",
            "mode": "unpinned_local",
            "issues": [],
        }

    repo_name = str(provenance.get("source_repo", "")).strip()
    commit = str(provenance.get("source_commit", "")).strip()
    digest = str(provenance.get("source_digest", "")).strip()
    issues: list[str] = []
    if not repo_name:
        issues.append("source_provenance_missing_repo")
    if not commit:
        issues.append("source_provenance_missing_commit")
    if not digest:
        issues.append("source_provenance_missing_digest")
    if issues:
        return {"status": "BLOCK", "mode": "multi_source_lock", "issues": issues}

    if source_locks_path is None:
        return {
            "status": "BLOCK",
            "mode": "multi_source_lock",
            "issues": ["source_locks_path_missing"],
        }
    locks, locks_digest = load_source_locks(source_locks_path)
    repos = locks["repositories"]
    if repo_name not in repos:
        return {
            "status": "BLOCK",
            "mode": "multi_source_lock",
            "issues": [f"unknown_source_repo:{repo_name}"],
            "source_locks_sha256": locks_digest,
        }
    entry = repos[repo_name] or {}
    expected_commit = str(entry.get("commit", "")).strip()
    if expected_commit and expected_commit != "workspace" and commit != expected_commit:
        issues.append(f"source_commit_mismatch:{commit}!={expected_commit}")
    pinned_digests = entry.get("pinned_digests")
    if isinstance(pinned_digests, Mapping):
        src_path = str(provenance.get("source_path", "")).strip()
        expected_digest = pinned_digests.get(src_path)
        if expected_digest and str(expected_digest) != digest:
            issues.append(f"source_digest_mismatch:{src_path}")
    return {
        "status": "PASS" if not issues else "BLOCK",
        "mode": "multi_source_lock",
        "source_repo": repo_name,
        "source_locks_sha256": locks_digest,
        "issues": issues,
    }
