"""Check an immutable paper day before reusing it or publishing new state."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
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


def _frame_digest(frame: pd.DataFrame) -> str:
    """Match paper_session/4.0 without importing helpers absent from pinned wheels."""
    if frame.empty:
        return hashlib.sha256(b"empty").hexdigest()
    canonical = frame.copy()
    for column in canonical.columns:
        series = canonical[column]
        if pd.api.types.is_datetime64_any_dtype(series.dtype):
            canonical[column] = (
                pd.to_datetime(series, errors="coerce", utc=True)
                .dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                .fillna("<NA>")
            )
    ordered = (
        canonical.sort_index(axis=1)
        .sort_values(list(canonical.columns), kind="mergesort")
        .reset_index(drop=True)
    )
    return hashlib.sha256(
        pd.util.hash_pandas_object(ordered, index=True).to_numpy().tobytes()
    ).hexdigest()


def _verify_plan_files(folder: Path, plan: dict[str, Any], row: dict[str, Any]) -> None:
    path = folder / "plan_manifest.json"
    if "plan_manifest_sha256" in row and digest(path) != row["plan_manifest_sha256"]:
        raise ValueError(f"Plan digest mismatch: {path}")
    if plan["schema_version"] != "paper_session/4.0" or plan["action"] != row["action"]:
        raise ValueError(f"Invalid plan identity: {path}")
    if plan["action"] not in {"REBALANCE", "HOLD_LAST_TARGET", "NO_POSITION", "LIQUIDATE_TO_CASH"}:
        raise ValueError(f"Invalid plan action: {path}")
    for name in ("target_portfolio_intent", "carried_target_portfolio_intent", "planned_orders"):
        file = folder / f"{name}.parquet"
        if not file.is_file() or file.is_symlink():
            raise ValueError(f"Missing or redirected plan artifact: {file}")
    if plan["action"] == "LIQUIDATE_TO_CASH":
        target = pd.DataFrame()
    else:
        name = (
            "target_portfolio_intent"
            if plan["action"] == "REBALANCE"
            else "carried_target_portfolio_intent"
        )
        target = pd.read_parquet(folder / f"{name}.parquet")
    orders = pd.read_parquet(folder / "planned_orders.parquet")
    if (
        _frame_digest(target) != plan["target_snapshot_sha256"]
        or _frame_digest(orders) != plan["planned_orders_sha256"]
    ):
        raise ValueError(f"Plan data digest mismatch: {path}")
    settlement = folder / "settlement_manifest.json"
    if settlement.exists() and _load_strict_json(settlement)["plan_manifest_sha256"] != digest(
        path
    ):
        raise ValueError(f"Plan settlement mismatch: {path}")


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
        plan_path = folder / "plan_manifest.json"
        if plan_path.is_symlink() or not folder.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"Redirected portfolio plan: {plan_path}")
        plan = _load_strict_json(plan_path)
        passed = {r["strategy_id"] for r in job["strategies"] if r["status"] == "PASS"}
        if not (
            digest(job_path) == meta["job_manifest_sha256"]
            and digest(report.parent / "index.html") == meta["index_sha256"]
            and job["status"] == "PASS"
            and job_dir == f"job_id={job['job_id']}"
            and plan["strategy_version"] == "portfolio_v1"
            and job["trade_date"] == job["data_latest_date"] == plan["plan_date"] == day
            and job["bundle_sha256"] == plan["data_bundle_sha256"] == meta["bundle_sha256"]
            and job["release_sha256"] == plan["release_sha256"] == meta["release_sha256"]
            and pf["portfolio_id"] == plan["strategy_id"] == portfolio
            and pf["status"] == plan["plan_status"] in {"READY", "CAPPED"}
            and plan["blocks"] == []
            and required <= passed
        ):
            raise ValueError(f"Inconsistent published receipts for {portfolio} on {day}")
        _verify_plan_files(folder, plan, pf)
        seen = set()
        for row in job["strategies"]:
            sid = row["strategy_id"]
            if not isinstance(sid, str) or not sid or Path(sid).name != sid or sid in seen:
                raise ValueError(f"Invalid or duplicate strategy in {job_path}")
            seen.add(sid)
            if row["status"] != "PASS":
                print(f"::warning::Optional {sid} {row['status']}", file=sys.stderr)
                continue
            # The recorded artifact_path may belong to a different runner.
            session = root / "state" / "paper" / f"strategy_id={sid}" / f"trade_date={day}"
            path = session / "plan_manifest.json"
            if (
                not path.is_file()
                or path.is_symlink()
                or not session.resolve().is_relative_to(root.resolve())
            ):
                raise ValueError(f"Missing or redirected strategy plan: {path}")
            single = _load_strict_json(path)
            if not (
                single["strategy_id"] == sid
                and single["strategy_version"] == row["version"]
                and single["plan_date"] == day
                and single["data_bundle_sha256"] == job["bundle_sha256"]
                and single["release_sha256"] == job["release_sha256"]
                and single["blocks"] == []
                and single["plan_status"] == row["health"]["plan_status"]
                and single["plan_status"]
                in {
                    "READY",
                    "NOT_SCHEDULED",
                    "HOLD_NOT_SCHEDULED",
                    "NO_REBALANCE_HOLD",
                    "EMPTY_SIGNAL_HOLD",
                }
            ):
                raise ValueError(f"Inconsistent strategy plan: {path}")
            _verify_plan_files(session, single, row)
        print(f"{portfolio} {day} PASS ({job_dir})", file=sys.stderr)
        return True
    return False


def missing_days(last: str, target: str) -> list[str]:
    if last >= target:
        raise ValueError(f"Cannot insert unverified {target} behind {last}")
    calendar = sessions(last, target, strict_coverage=True)
    days = [s.date().isoformat() for s in calendar]
    if not days or days[0] != last or days[-1] != target:
        raise ValueError(f"Invalid XSHG range {last} to {target}")
    return days[1:-1]


def pinned_command(config: Path, root: Path) -> list[str]:
    """Reuse only the known options of this combo's pinned pipeline."""
    app = config.parent.parent
    sha = subprocess.check_output(["git", "-C", str(app), "rev-parse", "HEAD"], text=True).strip()
    if sha != os.environ["CODE_VERSION_SHA"]:
        raise ValueError("No gap replay on a runtime override")
    workflow = os.environ["GITHUB_WORKFLOW_REF"].split("/.github/workflows/")[1].split("@")[0]
    source = subprocess.check_output(
        ["git", "-C", str(app), "show", f"{os.environ['GITHUB_SHA']}:.github/workflows/{workflow}"],
        text=True,
    )
    doc = yaml.safe_load(source)
    if (
        doc["env"]["CODE_VERSION_SHA"] != sha
        or doc["env"]["STATE_BRANCH"] != os.environ["STATE_BRANCH"]
    ):
        raise ValueError("Unexpected replay release or ledger")
    job = next(iter(doc["jobs"].values()))
    script = next(s["run"] for s in job["steps"] if s.get("id") == "paper")
    flags = [flag for flag in ("--sync-macro", "--sync-nav") if flag in script.split()]
    return [
        "bash",
        str(app / "tools/run_gha_combo_paper.sh"),
        "--combo",
        os.environ["COMBO_NAME"],
        "--config",
        str(config),
        "--work-root",
        str(root.resolve()),
        "--version-tag",
        os.environ["CODE_VERSION_TAG"],
        *flags,
    ]


def replay_before(
    root: Path, config: Path, target: str, portfolio: str, required: set[str]
) -> None:
    """Fill the unpublished tail inside the existing per-combo concurrency lock."""
    book = root / "state" / "portfolio" / f"strategy_id={portfolio}"
    plans = sorted(book.glob("trade_date=*/plan_manifest.json"))
    if not plans:
        if (root / "state" / "portfolio").exists() or list((root / "reports").glob("date=*")):
            raise ValueError("Cannot reconstruct an existing book without its last plan")
        return  # Original first-run path only.
    last = plans[-1].parent.name.removeprefix("trade_date=")
    days = missing_days(last, target)
    if not days:
        return
    if not published(root, last, portfolio, required):
        raise ValueError(f"Unverified prior session {last}")
    command = pinned_command(config, root)
    for day in days:
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
            print(f"### {portfolio} · {day} 补跑，仅计模拟账务，不计前瞻", file=out)
        subprocess.run([*command, "--target-date", day], check=True)
        if not published(root, day, portfolio, required):
            raise ValueError(f"Missing replay receipt {day}")
        prior = book / f"trade_date={last}"
        receipt = prior / "settlement_manifest.json"
        settlement = _load_strict_json(receipt)
        plan = _load_strict_json(book / f"trade_date={day}" / "plan_manifest.json")
        if not (
            settlement["settlement_date"] == day
            and settlement["settlement_status"] == "T1_SETTLED"
            and settlement["accounting_status"] == "PASS"
            and settlement["plan_manifest_sha256"] == digest(prior / "plan_manifest.json")
            and plan["previous_settlement_sha256"] == digest(receipt)
            and plan["release_sha256"] == os.environ["CODE_VERSION_SHA"]
            and plan["evidence_class"] == "engineering"
        ):
            raise ValueError(f"Invalid settlement chain on {day}")
        # The workflow commits the index even if the final day's data fetch fails.
        # Stage verified gap state with its reports so no orphan PASS can be published.
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        last = day


def main() -> None:
    mode, target, config, state = sys.argv[1:]
    cfg = yaml.safe_load(Path(config).read_text(encoding="utf-8"))
    policy_path = Path(config).parent / cfg["portfolio_policy"]
    policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    required = {s["strategy_id"] for s in cfg["strategies"] if s["enabled"] and s["required"]}
    now = pd.Timestamp.now(tz="Asia/Shanghai")
    day = trade_day(target, now)
    ok = published(Path(state), day, policy["portfolio_id"], required)
    if mode == "verify" and not ok:
        raise SystemExit(f"Missing PASS receipt for {day}")
    if mode == "prepare":
        if not ok:
            if day > trade_day("latest_closed", now):
                raise ValueError(f"Session not yet closed: {day}")
            replay_before(Path(state), Path(config), day, policy["portfolio_id"], required)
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
