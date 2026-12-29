"""Verify positive baseline decisions at the point of automated freeze."""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path
from typing import Any

from ..artifacts import sha256_file
from ..primitives import load_strict_json


def check_baseline(
    path: Path,
    base: dict[str, Any],
    trial: dict[str, Any],
    matrix: Path | None,
    profile_hash: str,
    cutoff: str,
) -> list[str]:
    keys = ("strategy_id", "strategy_version", "profile_id", "run_id")
    if not all(isinstance(base.get(k), str) and base[k].strip() for k in keys):
        return ["baseline_identity_missing"]
    if any(base[k] != trial.get(k) for k in keys[:3]):
        return ["baseline_trial_identity_mismatch"]
    if not profile_hash or profile_hash != base.get("profile_sha256"):
        return ["baseline_profile_mismatch"]
    if base.get("status") != "COMPLETE" or base.get("decision") not in ("PASS", "PROMOTE"):
        return ["baseline_run_blocked"]
    try:
        for key in ("run_manifest", "decision_file", "snapshot_manifest"):
            original = (path.parent / base[key]).resolve(strict=True)
            if (
                not original.is_relative_to(path.parent.resolve())
                or sha256_file(original) != base[key + "_sha256"]
            ):
                return ["baseline_source_mismatch"]
            data = load_strict_json(original)
            if not isinstance(data, dict):
                return ["baseline_source_invalid"]
            if key == "snapshot_manifest":
                continue
            if any(data.get(k) != base[k] for k in keys):
                return ["baseline_source_identity_mismatch"]
            if key == "decision_file" and data.get("decision") != base["decision"]:
                return ["baseline_decision_mismatch"]
            if key == "run_manifest" and any(
                data.get(k) != base[k]
                for k in (
                    "profile_sha256",
                    "snapshot_manifest_sha256",
                    "status",
                    "rule_sha256",
                    "execution",
                )
            ):
                return ["baseline_manifest_mismatch"]
            for doc in (base, data):
                if (
                    doc.get("hard_blocks")
                    or doc.get("hard_block_codes")
                    or doc.get("errors")
                    or doc.get("run_status", "COMPLETE") != "COMPLETE"
                    or doc.get("status", "COMPLETE") != "COMPLETE"
                    or doc.get("decision", base["decision"]) != base["decision"]
                ):
                    return ["baseline_run_blocked"]
        if matrix is None:
            return ["trial_matrix_missing"]
        with matrix.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        if any(
            not date.fromisoformat(r["start"])
            <= date.fromisoformat(r["end"])
            <= date.fromisoformat(cutoff)
            for r in rows
        ):
            return ["baseline_trial_dates_invalid"]
        matches = [
            r
            for r in rows
            if r["run_id"] == base["run_id"] and r["profile_id"] == base["profile_id"]
        ]
        if (
            len(matches) != 1
            or matches[0]["config_sha256"] != profile_hash
            or matches[0]["run_manifest_sha256"] != base["run_manifest_sha256"]
        ):
            return ["baseline_trial_mismatch"]
    except (OSError, KeyError, ValueError, TypeError, RuntimeError, csv.Error):
        return ["baseline_source_invalid"]
    return []
