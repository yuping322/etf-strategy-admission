"""Retry a missing ETF report once before the independent daily audit."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pandas as pd
import yaml
from audit_paper import check, git
from verify_paper_day import _reject_json_constant, trade_day


def recover(wf: Path, day: str, prior: str, apply: bool) -> str:
    try:
        check(wf, day)
        return "current"
    except ValueError as exc:
        if str(exc) != f"missing PASS report for {day}":
            raise
    # Both tag and state branch must already exist. Never retry an existing
    # partial report, or insert a date behind a more recent published book.
    env = yaml.safe_load(wf.read_text(encoding="utf-8"))["env"]
    tree = git("ls-tree", "--name-only", f"origin/{env['STATE_BRANCH']}:reports")
    if any(folder >= f"date={day}" for folder in tree.splitlines() if folder.startswith("date=")):
        raise ValueError("Existing report needs review")
    check(wf, prior)
    runs = json.loads(
        subprocess.check_output(
            [
                "gh",
                "api",
                f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/{wf.name}/runs?branch=main&per_page=10",
            ],
            text=True,
            timeout=45,
        ),
        parse_constant=_reject_json_constant,
    )["workflow_runs"]
    if any(r["status"] != "completed" for r in runs):
        return "already running"
    if not apply:
        return "would dispatch"
    subprocess.run(
        ["gh", "workflow", "run", wf.name, "--ref", "main", "-f", f"target_date={day}"],
        timeout=45,
        check=True,
    )
    return "dispatched for verification by paper-health"


def main() -> None:
    now = pd.Timestamp.now(tz="Asia/Shanghai")
    if now.hour >= 17 and os.getenv("APPLY") == "true":
        raise SystemExit("Catch-up window closed before the next regular run")
    day = trade_day("auto", now.normalize() - pd.Timedelta(minutes=1))
    prior = trade_day("auto", pd.Timestamp(day, tz="Asia/Shanghai") - pd.Timedelta(minutes=1))
    workflows = sorted(Path(".github/workflows").glob("paper-combo-*.yml"))
    if not workflows:
        raise SystemExit("No ETF workflows")
    failures = 0
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print(f"## ETF catch-up · {day}", file=out)
        for wf in workflows:
            try:
                status = recover(wf, day, prior, os.getenv("APPLY") == "true")
            except Exception as exc:
                status = str(exc)
                failures += 1
                print(f"::error::{wf.name} {exc}")
            line = f"- {wf.stem} · {status}"
            print(line)
            print(line, file=out)
    if failures:
        raise SystemExit(f"{failures} reports require review")


if __name__ == "__main__":
    main()
