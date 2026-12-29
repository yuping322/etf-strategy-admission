"""Calendar-first inspection. No ledger is opened for writing."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
import yaml

from etf_strategy_admission.core.io import load_strict_json
from etf_strategy_admission.data.trading_calendar import next_session, sessions
from etf_strategy_admission.runtime.state.forward import forward_exclusion, rebuild_forward_state

ROOT = Path(__file__).resolve().parents[2]
BOOKS = ROOT / "config/forward/books.yaml"
ZONE = "Asia/Shanghai"


def read(path):
    obj = load_strict_json(path)
    if not isinstance(obj, dict):
        raise ValueError(f"object expected in {path.name}")
    return obj


def replay(folder, capital=1_000_000):
    with TemporaryDirectory() as tmp:
        dest = Path(tmp) / folder.name
        shutil.copytree(folder, dest, ignore=shutil.ignore_patterns("state_v3.json"))
        return rebuild_forward_state(Path(tmp), folder.name.split("=", 1)[1], capital)


def at_open(day):
    return day.tz_localize(ZONE) + pd.Timedelta(hours=9, minutes=30)


def attempts(root):
    result = defaultdict(list)
    errors = []
    for p in sorted((root / "jobs").glob("job_id=*/manifest.json")):
        try:
            job = read(p)
            key = job.get("trade_date") or job["target_date"]
            result[key].append(str(job["status"]))
        except (KeyError, ValueError, OSError, TypeError) as exc:
            errors.append(f"{p.parent.name}: {exc}")
    return result, errors


def inspect_day(folder, t, asof, jobs):
    e = next_session(t)
    deadline = at_open(next_session(e))
    day = t.date().isoformat()
    execution = e.date().isoformat()
    path = folder / f"trade_date={day}"
    plan_file = path / "plan_manifest.json"
    settled_file = path / "settlement_manifest.json"
    row = dict(
        plan_date=day,
        execution_date=execution,
        due=asof >= deadline,
        deadline=deadline.isoformat(),
        plan_jobs=",".join(jobs.get(day, [])),
        settlement_jobs=",".join(jobs.get(execution, [])),
        settled=settled_file.exists(),
        data_valid=None,
        net_return=None,
        nav=None,
        release="",
        policy="",
        snapshot="",
        technical_pass=False,
        valid_forward_session=False,
    )
    issues = []
    if not row["plan_jobs"]:
        issues.append("no_plan_job")
    reason = "missing_plan" if asof >= at_open(e) else "awaiting_plan"
    if plan_file.exists():
        try:
            plan = read(plan_file)
            row.update(
                release=plan.get("release_sha256", ""),
                policy=plan.get("config_sha256", ""),
                snapshot=plan.get("data_bundle_sha256", ""),
                status=plan.get("plan_status"),
                evidence=plan.get("evidence_class"),
            )
            if (
                plan.get("plan_date") != day
                or plan.get("strategy_id") != folder.name.split("=", 1)[1]
            ):
                raise ValueError("wrong plan identity")
            st = read(settled_file) if row["settled"] else None
            reason = forward_exclusion(plan, st)
            row["technical_pass"] = not reason
            if reason == "pending" and row["due"]:
                reason = "missing_settlement"
            if plan.get("evidence_class") not in ("automated", "official"):
                issues.append("non_forward_book")
            if plan.get("blocks"):
                issues.append("plan_blocked")
            if st is not None:
                if st.get("accounting_status") != "PASS":
                    issues.append("accounting_failed")
                if st.get("operational_timeliness") != "ON_TIME":
                    issues.append("late_settlement")
                frame = pd.read_parquet(path / "daily_portfolio_pnl.parquet")
                if len(frame) != 1 or str(frame.iloc[0].trade_date)[:10] != execution:
                    raise ValueError("pnl date mismatch")
                for key in [
                    "net_return",
                    "nav",
                    "requested_notional",
                    "filled_notional",
                    "actual_target_drift",
                    "gross_turnover",
                    "cash_weight",
                    "slippage_return",
                    "explicit_fees",
                ]:
                    if key in frame:
                        row[key] = float(frame.iloc[0][key])
                if not all(math.isfinite(row[k]) for k in ("nav", "net_return")) or row["nav"] <= 0:
                    raise ValueError("missing pnl")
        except Exception as exc:
            issues.append(type(exc).__name__)
            reason = "corrupt_session"
            row.update(technical_pass=False, nav=None, net_return=None)
    if row["due"] and not row["settled"]:
        issues.append("missing_settlement")
    if reason:
        issues.insert(0, reason)
    row.update(reason=reason or "technical_pass", issues=",".join(dict.fromkeys(issues)))
    return row


def coverage(root, book, portfolio, first, through, asof, *, kind="portfolio", cohort="historical"):
    if asof.tz is None:
        raise ValueError("asof requires timezone")
    dates = sessions(first, through, strict_coverage=True)
    if dates.empty or dates[0] != pd.Timestamp(first):
        raise ValueError("invalid first plan date")
    if not portfolio or Path(portfolio).name != portfolio or kind not in {"portfolio", "paper"}:
        raise ValueError("invalid portfolio name")
    folder = root / kind / f"strategy_id={portfolio}"
    jobs, errors = attempts(root)
    try:
        if not folder.is_dir():
            raise FileNotFoundError(portfolio)
        state = replay(folder)
        chain = state.replay_sha256
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
        chain = ""
    rows = [inspect_day(folder, t, asof, jobs) for t in dates]
    frame = pd.DataFrame(rows).assign(book=book, cohort=cohort, chain_ok=bool(chain))
    identity = frame[["release", "policy"]].copy()
    identity.loc[frame.reason.isin(["missed", "missing_plan"]), :] = None
    identity = identity.ffill()
    frame["segment"] = identity.ne(identity.shift()).any(axis=1).cumsum()
    return frame, dict(book=book, chain=chain, errors=errors)


def export_git(repo, revision, prefix, out):
    import re
    import tarfile

    if not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("immutable revision required")
    args = ["git", "-C", str(repo), "archive", revision, *prefix]
    with subprocess.Popen(args, stdout=subprocess.PIPE) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for item in tar:
                if item.isfile():
                    tar.extract(item, out, filter="data")
                elif not item.isdir():
                    raise ValueError("non-regular archive member")
        if proc.wait():
            raise RuntimeError(f"archive failed: {revision}")


def audit(repo, out, personal=None, registry=BOOKS):
    spec = yaml.safe_load(registry.read_text(encoding="utf-8"))
    end = spec["through"]
    asof = at_open(next_session(pd.Timestamp(end)))
    results = []
    checks = []
    for name, b in spec["books"].items():
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            export_git(repo, b["revision"], ["state/portfolio", "state/jobs"], root)
            frame, check = coverage(
                root / "state", name, b["portfolio"], b["first_plan"], end, asof
            )
            results.append(frame.assign(revision=b["revision"], pinned_release=b["release"]))
            checks.append(check)
    if personal:
        frame, check = coverage(
            personal, "personal", "etf_momentum_return", "2026-08-03", end, asof, kind="paper"
        )
        results.append(frame)
        checks.append(check)
    data = pd.concat(results, ignore_index=True)
    data.to_parquet(out / "coverage.parquet", index=False)
    data.to_csv(out / "coverage.csv", index=False)
    (out / "chains.json").write_text(
        json.dumps(checks, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8"
    )
    lines = [
        f"# 前瞻审计 · {end}",
        "",
        "首日取首份可见计划。时点通过仍需另验资格。到期分母含静默漏日。",
        "",
        "| 账户 | 到期 | 已结算 | 时点与状态通过 | 待结算 | 缺计划或占位 | 计划迟到或无效 |"
        " 结算迟到或无效 | 工程身份首因 | 其他异常 | 链 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]

    def summary(name, x):
        counts = x.reason.value_counts()
        values = [
            x.due.sum(),
            x.settled.sum(),
            x.technical_pass.sum(),
            counts.get("pending", 0),
            counts.get("missed", 0) + counts.get("missing_plan", 0),
            counts.get("invalid_or_late_plan", 0),
            counts.get("invalid_or_late_settlement", 0),
            counts.get("non_forward_book", 0),
        ]
        values.append(len(x) - sum(values[2:]))
        lines.append(
            "| "
            + " | ".join([name, *map(str, values), "通过" if x.chain_ok.all() else "待查"])
            + " |"
        )

    summary("组合合计", data[data.book != "personal"])
    for name, x in data.groupby("book"):
        summary(name, x)
    (out / "coverage_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return data, checks


def target(now):
    end = now.tz_convert(ZONE).normalize().tz_localize(None)
    if now.tz_convert(ZONE).hour < 15:
        end -= pd.Timedelta("1d")
    return str(sessions(end - pd.Timedelta("30d"), end, strict_coverage=True)[-1].date())
