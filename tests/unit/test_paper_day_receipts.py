import ast
import json
from pathlib import Path

import pandas as pd
import pytest
import yaml

from tools.verify_paper_day import _load_strict_json, digest, published, trade_day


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
    wf = yaml.safe_load(path.read_text(encoding="utf-8"))
    triggers = wf.get("on") or wf[True]
    assert triggers["schedule"] == [{"cron": "17 1 * * 2-6"}]
    assert wf["permissions"] == {"contents": "read"}
    assert "workflow_dispatch" in triggers
    steps = wf["jobs"]["audit"]["steps"]
    assert any("tools/audit_paper.py" in str(s.get("run", "")) for s in steps)
    assert steps[-1].get("if") == "failure()"
    assert "tools/notify_webhook.py" in str(steps[-1].get("run", ""))


def test_paper_actions_use_immutable_revisions() -> None:
    for path in (Path(__file__).resolve().parents[2] / ".github/workflows").glob("paper-*.yml"):
        workflow = yaml.safe_load(path.read_text())
        for job in workflow["jobs"].values():
            for step in job["steps"]:
                if "uses" in step:
                    revision = step["uses"].split("@", 1)[1]
                    assert len(revision) == 40 and all(c in "0123456789abcdef" for c in revision)


def test_verify_paper_day_legacy_import_compatibility() -> None:
    """verify_paper_day.py runs inside older pinned release venvs lacking .core."""
    script = Path(__file__).resolve().parents[2] / "tools" / "verify_paper_day.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    allowed = {"etf_strategy_admission.data.trading_calendar"}
    pkg_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "etf_strategy_admission" or node.module.startswith(
                "etf_strategy_admission."
            ):
                pkg_imports.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "etf_strategy_admission" or alias.name.startswith(
                    "etf_strategy_admission."
                ):
                    pkg_imports.add(alias.name)
    assert pkg_imports <= allowed, f"Unexpected non-legacy imports: {sorted(pkg_imports - allowed)}"


def test_verify_paper_day_strict_json_rejects_nonstandard_constants(tmp_path: Path) -> None:
    valid = tmp_path / "valid.json"
    valid.write_text('{"status": "PASS", "value": 1.5}', encoding="utf-8")
    assert _load_strict_json(valid) == {"status": "PASS", "value": 1.5}

    for token in ("NaN", "Infinity", "-Infinity"):
        bad = tmp_path / f"bad_{token}.json"
        bad.write_text(f'{{"value": {token}}}', encoding="utf-8")
        with pytest.raises(ValueError, match="Non-standard JSON constant"):
            _load_strict_json(bad)


def test_all_paper_workflows_pin_python_and_use_main_calendar() -> None:
    wfs = sorted(
        (Path(__file__).resolve().parents[2] / ".github/workflows").glob("paper-combo-*.yml")
    )
    assert len(wfs) >= 18
    for path in wfs:
        text = path.read_text(encoding="utf-8")
        wf = yaml.safe_load(text)
        assert len(wf["jobs"]) == 1
        steps = next(iter(wf["jobs"].values()))["steps"]

        extract_step = next(
            s for s in steps if s.get("name", "").startswith("Verify scheduled release")
        )
        extract_run = str(extract_step.get("run", ""))
        assert (
            'git -C app show "$GITHUB_SHA:config/xshg_calendar_overrides.yaml" '
            '> "$RUNNER_TEMP/xshg_calendar_overrides.yaml"'
        ) in extract_run

        install_step = next(s for s in steps if s.get("name") == "Install frozen dependencies")
        assert "--python 3.12" in str(install_step.get("run", ""))

        receipts_step = next(s for s in steps if s.get("id") == "receipts")
        assert (
            'export ETF_XSHG_CALENDAR_OVERRIDES="$RUNNER_TEMP/xshg_calendar_overrides.yaml"'
            in str(receipts_step.get("run", ""))
        )

        paper_step = next(s for s in steps if s.get("id") == "paper")
        assert (
            paper_step["env"].get("ETF_XSHG_CALENDAR_OVERRIDES")
            == "${{ runner.temp }}/xshg_calendar_overrides.yaml"
        )
