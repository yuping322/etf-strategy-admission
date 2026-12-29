"""Check the current personal-paper invocation before reporting scheduler health."""

from __future__ import annotations

import re
import sys
from datetime import date
from pathlib import Path

from ...artifacts import artifact_hashes
from ...core.io import load_strict_json


def current_job(
    output: Path, jobs: Path, release_id: str, release_sha: str
) -> tuple[Path, str, str]:
    job = load_strict_json(output)
    job_id = job.get("job_id")
    if not isinstance(job_id, str) or not re.fullmatch(r"daily_paper_[a-zA-Z0-9_-]+", job_id):
        raise ValueError("invalid daily paper job id")
    path = jobs / f"job_id={job_id}" / "manifest.json"
    if not path.resolve().is_relative_to(jobs.resolve()) or load_strict_json(path) != job:
        raise ValueError("published manifest does not match the current job")
    if (
        not release_sha
        or job.get("release_sha256") != release_sha
        or job.get("release_id") != release_id
    ):
        raise ValueError("daily paper release mismatch")
    status = job.get("status")
    if status not in {"PASS", "NO_NEW_SESSION"}:
        raise ValueError("unexpected job status")
    day = date.fromisoformat(job["trade_date"]).isoformat()
    if status == "NO_NEW_SESSION":
        return path, status, day
    fingerprint = job.get("input_fingerprint")
    if not isinstance(fingerprint, str) or not re.fullmatch("[0-9a-f]{64}", fingerprint):
        raise ValueError("missing or invalid daily input fingerprint")
    return path, status, f"{day}_{release_sha[:12]}_{fingerprint[:12]}"


def check_review(directory: Path, strategy_id: str, version: str) -> None:
    """Reject incomplete, mismatched or blocked reviews, including idempotent replays."""
    manifest = load_strict_json(directory / "manifest.json")
    result = load_strict_json(directory / "result.json")
    status = load_strict_json(directory / "run_status.json")
    if (
        any(record.get("run_id") != directory.name for record in (manifest, result, status))
        or status.get("status") != "COMPLETE"
        or status.get("errors") != []
        or manifest.get("mode") != "periodic_review"
        or result.get("strategy_id") != strategy_id
        or result.get("strategy_version") != version
        or not result.get("input_sha256")
        or result.get("input_sha256") != manifest.get("input_sha256")
        or manifest.get("artifacts") != artifact_hashes(directory)
    ):
        raise ValueError("invalid personal paper review receipt")
    reasons = result.get("reasons")
    if not isinstance(reasons, list) or not all(isinstance(reason, str) for reason in reasons):
        raise ValueError("invalid personal paper review reasons")
    if result.get("recommendation") not in {"Continue", "Watch", "InsufficientSample"} or {
        "unresolved_p0_incident",
        "MISSED_FORWARD_SESSION",
        "data_validity_below_rule_minimum",
    }.intersection(reasons):
        raise ValueError(f"review requires intervention: {strategy_id} {reasons}")


if __name__ == "__main__":
    action, *args = sys.argv[1:]
    if action == "job":
        receipt = current_job(Path(args[0]), Path(args[1]), args[2], args[3])
        print(*receipt, sep="\t")
    elif action == "review":
        check_review(Path(args[0]), args[1], args[2])
    else:
        raise SystemExit("expected job or review")
