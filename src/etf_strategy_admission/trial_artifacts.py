"""Immutable artifacts for an explicitly supplied trial census."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from .artifacts import (
    artifact_hashes,
    base_manifest,
    prepare_run,
    publish_run,
    sha256_json,
    write_json,
)
from .core.io import atomic_write_csv
from .review.overfitting import trial_census


def build_trial_census_artifact(
    trials: pd.DataFrame,
    *,
    output_root: Path,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    source_evidence_id: str,
    observed_sharpe: float | None = None,
    observations: int | None = None,
) -> Path:
    """Persist a census from an explicit upstream trial matrix.

    An empty matrix or one without ``trial_id`` is rejected; ordinary
    strategy observations are never converted into a trial count.
    """
    if trials.empty or "trial_id" not in trials.columns:
        raise ValueError("explicit trial matrix with trial_id is required")
    valid_ids = trials["trial_id"].dropna().astype(str).str.strip()
    if valid_ids[valid_ids.ne("")].nunique() < 1:
        raise ValueError("explicit trial matrix must contain at least one non-empty trial_id")
    if not source_evidence_id.strip():
        raise ValueError("source_evidence_id is required")
    staging, final = prepare_run(output_root, run_id)
    config = {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "source_evidence_id": source_evidence_id,
        "observed_sharpe": observed_sharpe,
        "observations": observations,
    }
    try:
        atomic_write_csv(staging / "trial_matrix.csv", trials, index=False)
        summary: dict[str, Any] = trial_census(
            trials,
            observed_sharpe=observed_sharpe,
            observations=observations,
        )
        summary.update(config)
        canonical_trials = (
            trials.sort_index(axis=1).sort_values(list(trials.columns)).reset_index(drop=True)
        )
        summary["input_sha256"] = sha256_json(canonical_trials.to_dict(orient="records"))
        write_json(staging / "trial_census.json", summary)
        manifest = base_manifest(run_id, "trial_census", sha256_json(config))
        manifest.update(config)
        write_json(
            staging / "run_status.json",
            {"run_id": run_id, "status": "COMPLETE", "errors": []},
        )
        publish_run(staging, final)
        manifest["artifacts"] = artifact_hashes(final)
        write_json(final / "manifest.json", manifest)
        return final
    except Exception as exc:
        write_json(
            staging / "run_status.json",
            {"run_id": run_id, "status": "FAILED", "errors": [str(exc)]},
        )
        raise
