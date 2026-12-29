from pathlib import Path

import pytest


def test_only_retry_missing_day_after_verified_prior(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    import recover_paper as tool

    wf = tmp_path / "paper-combo-a.yml"
    wf.write_text("env: {STATE_BRANCH: paper-state/a}")
    today, prior = "2026-12-25", "2026-12-24"
    ok = {prior}
    calls = []

    def check(wf, day):
        if day not in ok:
            raise ValueError(f"missing PASS report for {day}")

    monkeypatch.setattr(tool, "check", check)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(tool, "git", lambda *args: "date=" + prior)
    monkeypatch.setattr(tool.subprocess, "check_output", lambda *a, **kw: '{"workflow_runs":[]}')
    monkeypatch.setattr(tool.subprocess, "run", lambda args, **kw: calls.append(args))
    assert tool.recover(wf, today, prior, False) == "would dispatch"
    ok.clear()
    with pytest.raises(ValueError):
        tool.recover(wf, today, prior, True)
    ok.add(prior)
    assert tool.recover(wf, today, prior, True).startswith("dispatched")
    monkeypatch.setattr(tool, "git", lambda *args: "date=" + today)
    with pytest.raises(ValueError):
        tool.recover(wf, today, prior, True)
    ok.add(today)
    assert tool.recover(wf, today, prior, True) == "current"
    assert calls == [
        ["gh", "workflow", "run", wf.name, "--ref", "main", "-f", "target_date=" + today]
    ]


def test_dispatch_latest_when_two_open_sessions_are_missing(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    import recover_paper as tool

    wf = tmp_path / "paper-combo-a.yml"
    wf.write_text("env: {STATE_BRANCH: paper-state/a}")
    checked = []

    def check(wf, day):
        checked.append(day)
        if day != "2026-12-24":
            raise ValueError(f"missing PASS report for {day}")

    monkeypatch.setattr(tool, "check", check)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(tool, "git", lambda *args: "date=2026-12-24")
    monkeypatch.setattr(tool.subprocess, "check_output", lambda *a, **kw: '{"workflow_runs":[]}')
    assert tool.recover(wf, "2026-12-28", "2026-12-25", False) == "would dispatch"
    assert checked == ["2026-12-28", "2026-12-24"]
