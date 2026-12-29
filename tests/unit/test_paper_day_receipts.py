import ast
import hashlib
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
                job_id=job_id.removeprefix("job_id="),
                portfolio={"portfolio_id": "pf", "status": "CAPPED", "action": "NO_POSITION"},
                strategies=[
                    {
                        "strategy_id": "one",
                        "status": "PASS",
                        "version": "v1",
                        "health": {"plan_status": "NOT_SCHEDULED"},
                        "action": "NO_POSITION",
                    }
                ],
            )
        )
    )
    empty = hashlib.sha256(b"empty").hexdigest()
    plan.write_text(
        json.dumps(
            dict(
                schema_version="paper_session/4.0",
                action="NO_POSITION",
                planned_orders_sha256=empty,
                target_snapshot_sha256=empty,
                plan_date=day,
                plan_status="CAPPED",
                strategy_id="pf",
                strategy_version="portfolio_v1",
                blocks=[],
                data_bundle_sha256="bundle",
                release_sha256="code",
            )
        )
    )
    strategy = root / f"state/paper/strategy_id=one/trade_date={day}/plan_manifest.json"
    strategy.parent.mkdir(parents=True)
    for folder in [plan.parent, strategy.parent]:
        for name in (
            "target_portfolio_intent",
            "carried_target_portfolio_intent",
            "planned_orders",
        ):
            pd.DataFrame().to_parquet(folder / f"{name}.parquet")
    single = dict(
        json.loads(plan.read_text()),
        strategy_id="one",
        strategy_version="v1",
        plan_status="NOT_SCHEDULED",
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
    with pytest.raises(ValueError, match="Missing or redirected strategy plan"):
        published(root, day, "pf", {"one"})
    strategy.write_text("{bad")
    with pytest.raises(ValueError):
        published(root, day, "pf", {"one"})
    for field, bad in [
        ("strategy_version", "old"),
        ("plan_date", "1999-01-01"),
        ("blocks", ["BLOCKED"]),
        ("plan_status", "BLOCKED_SIGNAL"),
        ("release_sha256", "other"),
        ("data_bundle_sha256", "other"),
    ]:
        strategy.write_text(json.dumps({**single, field: bad}))
        with pytest.raises(ValueError, match="Inconsistent strategy plan"):
            published(root, day, "pf", {"one"})
    strategy.write_text(json.dumps(single))
    orders = strategy.parent / "planned_orders.parquet"
    pd.DataFrame({"amount": [1]}).to_parquet(orders)
    with pytest.raises(ValueError, match="Plan data digest mismatch"):
        published(root, day, "pf", {"one"})
    pd.DataFrame().to_parquet(orders)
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


def test_only_replay_intervening_exchange_days() -> None:
    from tools.verify_paper_day import missing_days

    assert missing_days("2026-12-24", "2026-12-29") == ["2026-12-25", "2026-12-28"]
    assert missing_days("2026-12-25", "2026-12-28") == []
    with pytest.raises(ValueError):
        missing_days("2026-12-28", "2026-12-25")
    with pytest.raises(ValueError):
        missing_days("2026-12-24", "2026-12-26")


@pytest.mark.parametrize("fail", [False, True])
def test_prepare_runs_verified_days_before_latest(tmp_path, monkeypatch, fail):
    from tools import verify_paper_day as tool

    book = tmp_path / "state/portfolio/strategy_id=pf"
    prior = book / "trade_date=2026-12-24"
    prior.mkdir(parents=True)
    (prior / "plan_manifest.json").write_text("{}")
    calls = []
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("CODE_VERSION_SHA", "locked")
    monkeypatch.setattr(tool, "pinned_command", lambda *a: ["pipeline", "--sync-nav"])
    monkeypatch.setattr(tool, "published", lambda root, day, *a: not fail or day == "2026-12-24")

    def run(cmd, check):
        nonlocal prior
        assert check
        if cmd[0] == "git":
            calls.append("checkpoint")
            return
        assert cmd[:3] == ["pipeline", "--sync-nav", "--target-date"]
        day = cmd[-1]
        calls.append(day)
        receipt = prior / "settlement_manifest.json"
        receipt.write_text(
            json.dumps(
                {
                    "settlement_date": day,
                    "settlement_status": "T1_SETTLED",
                    "accounting_status": "PASS",
                    "plan_manifest_sha256": digest(prior / "plan_manifest.json"),
                }
            )
        )
        prior = book / f"trade_date={day}"
        prior.mkdir()
        (prior / "plan_manifest.json").write_text(
            json.dumps(
                {
                    "previous_settlement_sha256": digest(receipt),
                    "release_sha256": "locked",
                    "evidence_class": "engineering",
                }
            )
        )

    monkeypatch.setattr(tool.subprocess, "run", run)
    args = (tmp_path, Path("app/config/a.yaml"), "2026-12-29", "pf", {"a"})
    if fail:
        with pytest.raises(ValueError, match="Missing replay receipt"):
            tool.replay_before(*args)
        assert calls == ["2026-12-25"]
    else:
        tool.replay_before(*args)
        assert calls == ["2026-12-25", "checkpoint", "2026-12-28", "checkpoint"]
        tool.replay_before(*args)
        assert len(calls) == 4


def test_pinned_gap_invocations_keep_every_combo_option(monkeypatch, tmp_path):
    from tools import verify_paper_day as tool

    for wf in Path(".github/workflows").glob("paper-combo-*.yml"):
        source = wf.read_text()
        env = yaml.safe_load(source)["env"]
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("GITHUB_WORKFLOW_REF", f"owner/repo/{wf}@refs/heads/main")
        monkeypatch.setenv("GITHUB_SHA", "workflow-commit")

        def output(cmd, text):
            return env["CODE_VERSION_SHA"] if "rev-parse" in cmd else source

        monkeypatch.setattr(tool.subprocess, "check_output", output)
        cmd = tool.pinned_command(Path("app") / env["CONFIG_REL"], tmp_path)
        assert env["CODE_VERSION_TAG"] in cmd
        for flag in ("--sync-nav", "--sync-macro"):
            assert (flag in cmd) == (flag in source)
