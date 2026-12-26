"""Check an immutable paper day before reusing it or publishing new state."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

# Keep standalone compatibility: workflows extract this file from main and run it
# inside older pinned release tags' venvs that predate etf_strategy_admission.core.
from etf_strategy_admission.data.trading_calendar import sessions


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant is not allowed: {token}")


def _load_strict_json(path: Path) -> Any:
    return json.loads(
        path.read_text(encoding="utf-8"),
        parse_constant=_reject_json_constant,
    )


def trade_day(target: str, now: pd.Timestamp) -> str:
    if target not in {"auto", "latest_closed"}:
        return date.fromisoformat(target).isoformat()
    if now.tzinfo is not None:
        now = now.tz_convert("Asia/Shanghai")
    end = now.normalize().tz_localize(None)
    for day in reversed(sessions(end - pd.Timedelta(days=20), end)):
        if day.date() < now.date() or (now.hour, now.minute) >= (15, 5):
            return day.date().isoformat()
    raise ValueError("No recent closed XSHG session")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def published(root: Path, day: str, portfolio: str, required: set[str]) -> bool:
    folder = root / "state" / "portfolio" / f"strategy_id={portfolio}" / f"trade_date={day}"
    for report in sorted((root / "reports").glob(f"date={day}*/manifest.json")):
        meta = _load_strict_json(report)
        if meta["status"] != "PASS" or meta["trade_date"] != day:
            continue
        job_dir = Path(meta["job_manifest"]).parent.name
        if not job_dir.startswith(f"job_id=daily_paper_{day}_"):
            raise ValueError(f"Unexpected job path in {report}")
        job_path = root / "state" / "jobs" / job_dir / "manifest.json"
        job = _load_strict_json(job_path)
        pf = job.get("portfolio") or {}
        plan = _load_strict_json(folder / "plan_manifest.json")
        passed = {r["strategy_id"] for r in job["strategies"] if r["status"] == "PASS"}
        if not (
            digest(job_path) == meta["job_manifest_sha256"]
            and digest(report.parent / "index.html") == meta["index_sha256"]
            and job["status"] == "PASS"
            and job["trade_date"] == job["data_latest_date"] == plan["plan_date"] == day
            and job["bundle_sha256"] == plan["data_bundle_sha256"] == meta["bundle_sha256"]
            and job["release_sha256"] == plan["release_sha256"] == meta["release_sha256"]
            and pf["portfolio_id"] == plan["strategy_id"] == portfolio
            and pf["status"] == plan["plan_status"] in {"READY", "CAPPED"}
            and not plan["blocks"]
            and required <= passed
        ):
            raise ValueError(f"Inconsistent published receipts for {portfolio} on {day}")
        print(f"{portfolio} {day} PASS ({job_dir})", file=sys.stderr)
        for row in job["strategies"]:
            if row["status"] != "PASS":
                print(f"::warning::Optional {row['strategy_id']} {row['status']}", file=sys.stderr)
        return True
    return False


def main() -> None:
    mode, target, config, state = sys.argv[1:]
    cfg = yaml.safe_load(Path(config).read_text(encoding="utf-8"))
    policy_path = Path(config).parent / cfg["portfolio_policy"]
    policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    required = {s["strategy_id"] for s in cfg["strategies"] if s["enabled"] and s["required"]}
    day = trade_day(target, pd.Timestamp.now(tz="Asia/Shanghai"))
    ok = published(Path(state), day, policy["portfolio_id"], required)
    if mode == "verify" and not ok:
        raise SystemExit(f"Missing PASS receipt for {day}")
    if mode == "prepare":
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
            print(f"published={str(ok).lower()}", file=out)
            print(f"day={day}", file=out)
        if ok:
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
                print(
                    f"{policy['portfolio_id']} · {day} already published and verified. No rewrite.",
                    file=summary,
                )


if __name__ == "__main__":
    main()
