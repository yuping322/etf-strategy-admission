"""Personal controller must bind one invocation and surface blocking reviews."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from etf_strategy_admission.artifacts import artifact_hashes, write_json
from etf_strategy_admission.runtime.paper.cron_receipts import check_review, current_job


def test_job_uses_invocation_not_newest_file(tmp_path: Path) -> None:
    job = dict(
        job_id="daily_paper_run",
        trade_date="2026-12-28",
        status="PASS",
        release_id="r2",
        release_sha256="a" * 64,
        input_fingerprint="b" * 64,
    )
    output = tmp_path / "stdout"
    jobs = tmp_path / "jobs"
    path = jobs / "job_id=daily_paper_run" / "manifest.json"
    write_json(output, job)
    write_json(path, job)
    write_json(jobs / "job_id=unrelated" / "manifest.json", {"status": "NO_NEW_SESSION"})
    manifest, status, key = current_job(output, jobs, "r2", "a" * 64)
    assert (manifest, status, key) == (path, "PASS", "2026-12-28_aaaaaaaaaaaa_bbbbbbbbbbbb")
    with pytest.raises(ValueError, match="release"):
        current_job(output, jobs, "r1", "a" * 64)
    write_json(path, {**job, "status": "FAILED"})
    with pytest.raises(ValueError, match="manifest"):
        current_job(output, jobs, "r2", "a" * 64)
    write_json(output, {**job, "job_id": "../other"})
    with pytest.raises(ValueError, match="job id"):
        current_job(output, jobs, "r2", "a" * 64)


@pytest.mark.parametrize(
    "recommendation,reason",
    [
        ("Watch", "unresolved_p0_incident"),
        ("Watch", "MISSED_FORWARD_SESSION"),
        ("Watch", "data_validity_below_rule_minimum"),
        ("Kill", "drawdown_kill_rule"),
        ("Degrade", "drawdown_degrade_rule"),
    ],
)
def test_review_checks_blocked_cached_and_tampered_results(
    tmp_path: Path,
    recommendation: str,
    reason: str,
) -> None:
    directory = tmp_path / "review"
    result = dict(
        run_id="review",
        strategy_id="a",
        strategy_version="v1",
        recommendation="Watch",
        reasons=["formal_review_at_60_sessions"],
        input_sha256="a" * 64,
    )
    write_json(directory / "run_status.json", dict(run_id="review", status="COMPLETE", errors=[]))

    def seal() -> None:
        write_json(
            directory / "manifest.json",
            dict(
                run_id="review",
                mode="periodic_review",
                input_sha256="a" * 64,
                artifacts=artifact_hashes(directory),
            ),
        )

    write_json(directory / "result.json", result)
    seal()
    check_review(directory, "a", "v1")
    with pytest.raises(ValueError, match="invalid"):
        check_review(directory, "a", "v2")
    write_json(
        directory / "result.json", {**result, "recommendation": recommendation, "reasons": [reason]}
    )
    with pytest.raises(ValueError, match="invalid"):
        check_review(directory, "a", "v1")
    seal()
    with pytest.raises(ValueError, match="intervention"):
        check_review(directory, "a", "v1")


def test_personal_wrapper_does_not_select_by_mtime() -> None:
    script = (Path(__file__).parents[2] / "tools" / "run_personal_forward_cron.sh").read_text()
    assert "st_mtime" not in script
    assert script.count('"$RECEIPTS" review') == 2
    assert '--job-manifest "$JOB_MANIFEST"' in script


@pytest.mark.parametrize(
    "scenario", ["holiday", "review_error", "source_error", "blocked", "watch"]
)
def test_personal_controller_exit_and_heartbeat(tmp_path: Path, scenario: str) -> None:
    # Run only the controller tail. No real data fetch, paper writes or webhooks.
    script = (Path(__file__).parents[2] / "tools" / "run_personal_forward_cron.sh").read_text()
    tail = script[script.index('STAGE="daily_paper_run"') :]
    job = dict(
        job_id="daily_paper_run",
        trade_date="2026-12-28",
        status="NO_NEW_SESSION" if scenario == "holiday" else "PASS",
        release_id="r2",
        release_sha256="a" * 64,
        input_fingerprint="b" * 64,
    )
    write_json(tmp_path / "jobs/job_id=daily_paper_run/manifest.json", job)
    write_json(tmp_path / "config.json", {"strategies": [{"strategy_id": "a", "version": "v1"}]})
    write_json(tmp_path / "evidence.json", {})
    cli = tmp_path / "cli"
    cli.write_text(
        '#!/bin/bash\nif [ "$1" = daily-paper-run ]; then\n'
        "  cat jobs/job_id=daily_paper_run/manifest.json\nelse\n  exit 7\nfi\n"
    )
    cli.chmod(0o700)
    if scenario != "review_error":
        run = "personal_forward_review_a_v1_2026-12-28_aaaaaaaaaaaa_bbbbbbbbbbbb"
        review = tmp_path / "reviews" / run
        common = dict(run_id=run, input_sha256="c" * 64)
        write_json(review / "run_status.json", dict(run_id=run, status="COMPLETE", errors=[]))
        write_json(
            review / "result.json",
            dict(
                **common,
                strategy_id="a",
                strategy_version="v1",
                recommendation="Watch",
                reasons=["unresolved_p0_incident" if scenario == "blocked" else "short_sample"],
            ),
        )
        write_json(
            review / "manifest.json",
            dict(**common, mode="periodic_review", artifacts=artifact_hashes(review)),
        )
    setup = """
set -eu
STATE_ROOT=. RELEASE_ROOT=. REPORT_ROOT=. ACTIVE_BUNDLE=.
CONFIG=config.json EVIDENCE_SET=evidence.json CLI=./cli
ETF_XSHG_CALENDAR_OVERRIDES=missing ALERT_SENT=0
alert() { echo "ALERT $1"; ALERT_SENT=1; }
ping_heartbeat() { echo "heartbeat $1"; }
notify_webhook() { echo "notify $*"; }
"""
    result = subprocess.run(
        ["bash", "-c", setup + tail],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "PYTHON": sys.executable,
            "PYTHONPATH": os.pathsep.join(sys.path),
            "TMPDIR": str(tmp_path),
            "ETF_ADMISSION_RELEASE_ID": "r2",
            "ETF_ADMISSION_RELEASE_SHA256": "a" * 64,
            "source_update_failed": "1" if scenario == "source_error" else "0",
            "fetch_code": "9",
        },
        capture_output=True,
        text=True,
    )
    expected = {"review_error": 7, "source_error": 9, "blocked": 1}.get(scenario, 0)
    assert result.returncode == expected, result.stderr
    assert ("heartbeat ok" in result.stdout) == (expected == 0)
    assert ("notify --level info" in result.stdout) == (scenario == "watch")
    assert result.stdout.count("ALERT ") == int(expected != 0)
