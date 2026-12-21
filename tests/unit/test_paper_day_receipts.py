import json
from pathlib import Path

import pandas as pd
import pytest
import yaml

from tools.verify_paper_day import digest, published, trade_day


def test_scheduled_cutoff() -> None:
    tz = "Asia/Shanghai"
    assert trade_day("auto", pd.Timestamp("2026-12-21 15:04", tz=tz)) == "2026-12-18"
    assert trade_day("latest_closed", pd.Timestamp("2026-12-21 15:05", tz=tz)) == "2026-12-21"
    assert trade_day("auto", pd.Timestamp("2026-12-22 00:12", tz=tz)) == "2026-12-21"


def test_skip_only_verified_paper_day(tmp_path: Path) -> None:
    day = "2026-12-21"
    root = tmp_path
    assert not published(root, day, "pf", {"one"})
    first = root / f"reports/date={day}/manifest.json"
    first.parent.mkdir(parents=True)
    first.write_text(json.dumps({"status": "PARTIAL", "trade_date": day}))
    assert not published(root, day, "pf", {"one"})
    job_id = f"job_id=daily_paper_{day}_abc_123"
    job = root / "state/jobs" / job_id / "manifest.json"
    report = root / f"reports/date={day}__{job_id}/manifest.json"
    plan = root / f"state/portfolio/strategy_id=pf/trade_date={day}/plan_manifest.json"
    for path in (report, job, plan):
        path.parent.mkdir(parents=True)
    base = dict(status="PASS", trade_date=day, bundle_sha256="bundle", release_sha256="code")
    job.write_text(
        json.dumps(
            dict(
                **base,
                data_latest_date=day,
                portfolio={"portfolio_id": "pf", "status": "CAPPED"},
                strategies=[{"strategy_id": "one", "status": "PASS"}],
            )
        )
    )
    plan.write_text(
        json.dumps(
            dict(
                plan_date=day,
                plan_status="CAPPED",
                strategy_id="pf",
                blocks=[],
                data_bundle_sha256="bundle",
                release_sha256="code",
            )
        )
    )
    index = report.parent / "index.html"
    index.write_text("report")
    report.write_text(
        json.dumps(
            dict(
                **base,
                job_manifest=str(job),
                job_manifest_sha256=digest(job),
                index_sha256=digest(index),
            )
        )
    )
    assert published(root, day, "pf", {"one"})
    with pytest.raises(ValueError):
        published(root, day, "pf", {"missing"})
    index.write_text("bad")
    with pytest.raises(ValueError):
        published(root, day, "pf", {"one"})


def test_morning_audit_is_read_only() -> None:
    path = Path(__file__).resolve().parents[2] / ".github/workflows/paper-health.yml"
    wf = yaml.safe_load(path.read_text())
    triggers = wf.get("on") or wf[True]
    assert triggers["schedule"] == [{"cron": "17 1 * * 2-6"}]
    assert wf["permissions"] == {"contents": "read"}
    assert "workflow_dispatch" in triggers
    assert "tools/audit_paper.py" in wf["jobs"]["audit"]["steps"][-1]["run"]


def test_paper_actions_use_immutable_revisions() -> None:
    for path in (Path(__file__).resolve().parents[2] / ".github/workflows").glob("paper-*.yml"):
        workflow = yaml.safe_load(path.read_text())
        for job in workflow["jobs"].values():
            for step in job["steps"]:
                if "uses" in step:
                    revision = step["uses"].split("@", 1)[1]
                    assert len(revision) == 40 and all(c in "0123456789abcdef" for c in revision)
