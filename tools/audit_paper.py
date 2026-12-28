"""Read-only morning check of each routine's tag, branch, job and report."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pandas as pd
import yaml
from verify_paper_day import published, trade_day


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def check(wf: Path, day: str) -> None:
    data = yaml.safe_load(wf.read_text(encoding="utf-8"))
    env = data["env"]
    tag = env["CODE_VERSION_TAG"]
    branch = env["STATE_BRANCH"]
    git(
        "fetch",
        "--quiet",
        "--depth=1",
        "--no-tags",
        "origin",
        f"refs/tags/{tag}:refs/tags/{tag}",
        f"refs/heads/{branch}:refs/remotes/origin/{branch}",
    )
    if git("rev-parse", f"refs/tags/{tag}^{{commit}}") != env["CODE_VERSION_SHA"]:
        raise ValueError("pinned commit differs from tag")
    cfg_path = Path(env["CONFIG_REL"])
    cfg = yaml.safe_load(git("show", f"{tag}:{cfg_path}"))
    policy = yaml.safe_load(git("show", f"{tag}:{cfg_path.parent / cfg['portfolio_policy']}"))
    required = {s["strategy_id"] for s in cfg["strategies"] if s["enabled"] and s["required"]}
    with tempfile.TemporaryDirectory() as dest:
        git("worktree", "add", "--quiet", "--detach", dest, f"origin/{branch}")
        try:
            if not published(Path(dest), day, policy["portfolio_id"], required):
                raise ValueError(f"missing PASS report for {day}")
        finally:
            git("worktree", "remove", "--force", dest)


def main() -> None:
    # Resolve as of yesterday after close, even when the runner starts late.
    now = pd.Timestamp.now(tz="Asia/Shanghai")
    day = trade_day(os.getenv("TARGET_DATE") or "auto", now.normalize() - pd.Timedelta(minutes=1))
    files = sorted(Path(".github/workflows").glob("paper-combo-*.yml"))
    expected = {str(p) for p in Path("config").glob("daily_paper_combo_*.yaml")}
    actual = [yaml.safe_load(p.read_text(encoding="utf-8"))["env"]["CONFIG_REL"] for p in files]
    if not files or set(actual) != expected or len(files) != len(expected):
        raise SystemExit("Mismatch between combo configs and scheduled workflows")
    failures = 0
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
        print(f"## ETF paper · {day}", file=out)
        for wf in files:
            try:
                check(wf, day)
                print(f"- {wf.stem} · PASS", file=out)
            except Exception as exc:
                failures += 1
                print(f"::error::{wf.stem} {exc}")
                print(f"- {wf.stem} · FAILED", file=out)
    if failures:
        raise SystemExit(f"{failures} paper checks failed for {day}")


if __name__ == "__main__":
    main()
