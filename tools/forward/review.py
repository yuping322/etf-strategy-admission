"""Read verified engineering books. Never promote a candidate from this module."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import yaml

from etf_strategy_admission.core.hashing import sha256_file
from etf_strategy_admission.rules import load_rules

from . import diagnostics
from .board import render
from .coverage import ROOT, coverage, read
from .evidence import RULES, dump, require
from .qualification import checked_days
from .runner import verify


def rules():
    raw = yaml.safe_load(RULES.read_text(encoding="utf-8"))
    require(raw["rule_set_id"] == "etf_decision_rules/3.0", "wrong rules")
    result = load_rules(ROOT, raw["rule_set_id"])
    require(result.forward_gates == raw["forward_gates"], "incomplete forward gates")
    return result


def streak(mask):
    return int(mask.astype(int).iloc[::-1].cumprod().sum())


def qualified(x):
    require(
        not x.execution_date.duplicated().any()
        and x.book.nunique() == 1
        and x.cohort.nunique() == 1,
        "mixed or duplicate observation",
    )
    flags = ["settled", "due", "technical_pass", "valid_forward_session", "data_valid", "chain_ok"]
    for name in flags:
        require(
            all(type(v) is bool or pd.isna(v) for v in x[name].tolist()), "ambiguous validity flag"
        )
    mask = x[flags].eq(True).fillna(False).all(axis=1)
    if "evidence" in x:
        mask &= x.evidence.isin(["automated", "official"])
    return mask & np.isfinite(pd.to_numeric(x.net_return, errors="coerce"))


def metrics(x, gates, incidents=()):
    x = x.sort_values("execution_date")
    valid = qualified(x)
    due = x.due.eq(True)
    n = int(valid.sum())
    d = int(due.sum())
    data = float(x.loc[due, "data_valid"].eq(True).fillna(False).sum() / d) if d else None
    full = x[x.settled]
    values = pd.to_numeric(full.net_return, errors="coerce")
    broken = not x.chain_ok.all() or bool((due & ~x.settled).any()) or not np.isfinite(values).all()
    dd = net = underwater = stress = None
    if len(full) and not broken:
        nav = np.r_[1.0, (1 + values).cumprod()]
        dd = float((nav / np.maximum.accumulate(nav) - 1).min())
        net = float(nav[-1] - 1)
        underwater = diagnostics.longest(pd.Series(nav < np.maximum.accumulate(nav)))
        if "slippage_return" in full and full.slippage_return.notna().all():
            stress = float((1 + values - full.slippage_return.abs()).prod() - 1)
    target = next(
        (
            gates[k]
            for k in ("notice_sessions", "review_sessions", "upgrade_sessions")
            if n < gates[k]
        ),
        None,
    )
    if broken:
        stage = "BLOCKED"
    elif dd is not None and dd <= gates["drawdown_kill"]:
        stage = "KILL_REVIEW"
    elif dd is not None and dd <= gates["drawdown_degrade"]:
        stage = "DEGRADE_REVIEW"
    elif incidents:
        stage = "INCIDENT"
    elif n < gates["notice_sessions"]:
        stage = "COLLECT"
    elif n < gates["review_sessions"]:
        stage = "NOTICE"
    elif data is None or data < gates["data_validity_min"]:
        stage = "QUALITY_HOLD"
    elif n < gates["upgrade_sessions"]:
        stage = "REVIEW"
    else:
        stage = "SAMPLE_READY"
    fill = None
    if not broken and "requested_notional" in full and full.requested_notional.sum() > 0:
        fill = float(full.filled_notional.sum() / full.requested_notional.sum())
    return dict(
        job_pass_rate=(
            float(x.loc[due, "plan_jobs"].str.split(",").map(lambda v: "PASS" in v).mean())
            if d and "plan_jobs" in x
            else None
        ),
        valid_rate=n / d if d else None,
        **diagnostics.windows(valid, due),
        longest_underwater=underwater,
        double_slippage_net=stress,
        due=d,
        valid=n,
        consecutive=streak(valid[due]),
        data_validity=data,
        remaining=target - n if target else 0,
        stage=stage,
        settled=len(full),
        full_net=net,
        drawdown=dd,
        amount_fill=fill,
        valid_net=float((1 + x.loc[valid, "net_return"]).prod() - 1) if n else None,
        sample_ready=n >= gates["upgrade_sessions"],
        eligible_for_upgrade=False,
    )


def pair(a, b):
    left = a.assign(ok=qualified(a))
    right = b.assign(ok=qualified(b))
    z = left.merge(
        right, on="execution_date", how="outer", suffixes=("_n", "_p"), validate="one_to_one"
    ).sort_values("execution_date")
    same = (
        (z.cohort_n == z.cohort_p)
        & z.snapshot_n.notna()
        & z.snapshot_n.ne("")
        & (z.snapshot_n == z.snapshot_p)
        & (z.release_n == z.release_p)
        & z.release_n.ne("")
    )
    z["paired"] = same & z.ok_n.eq(True) & z.ok_p.eq(True)
    return z


def attribution(folder, instruments, facts):
    prior = {}
    shares = {}
    rows = []
    for p in sorted(folder.glob("trade_date=*/settlement_manifest.json")):
        meta = read(p)
        df = pd.read_parquet(p.parent / "holdings.parquet")
        trades = pd.read_parquet(p.parent / "execution.parquet")
        pnl = pd.read_parquet(p.parent / "daily_portfolio_pnl.parquet").iloc[0]
        facts[meta["settlement_date"]] = diagnostics.settlement(p.parent, df, trades, instruments)
        now = {row.security_code: float(row.market_value) for row in df.itertuples()}
        diff = {code: now.get(code, 0) - prior.get(code, 0) for code in set(now) | set(prior)}
        for order in trades.itertuples():
            code = order.security_code
            cash = order.filled_notional * (1 if order.side == "sell" else -1)
            diff[code] = (
                diff.get(code, 0) + cash - order.tax - order.commission - order.exchange_fee
            )
        for ca in meta.get("corporate_actions", []):
            code = ca["security_code"]
            if ca["action_type"] == "cash_dividend":
                diff[code] = diff.get(code, 0) + shares.get(code, 0) * ca["cash_per_share"]
        residual = float(pnl.nav_close - pnl.nav_open - sum(diff.values()))
        require(math.isfinite(residual) and abs(residual) < 0.01, "unreconciled attribution")
        rows.append({"execution_date": meta["settlement_date"], "residual": residual, **diff})
        prior = now
        shares = {row.security_code: row.shares for row in df.itertuples()}
    return pd.DataFrame(rows).fillna(0)


def open_incidents(root):
    active = set()
    for p in sorted((root / "incidents").glob("*.json")):
        event = read(p)
        key = event["id"]
        if event["action"] == "open":
            require(key not in active, "already open")
            active.add(key)
        else:
            require(
                event["action"] == "resolve" and key in active and event["proof_sha256"],
                "invalid resolution",
            )
            active.remove(key)
    return sorted(active)


def review(root, out, asof):
    history = verify(root)
    require(history, "no history")
    last = history[-1]
    formal = last["mode"] == "automated"
    certified = checked_days(root, history) if formal else {}
    payload = root / "days" / last["day"] / "payload"
    frozen = read(payload / "release.json")
    require(frozen["files"][str(RULES.relative_to(ROOT))] == sha256_file(RULES), "rule drift")
    require(
        asof.tz is not None and asof >= pd.Timestamp(last["captured_at"]),
        "review cutoff precedes archived data",
    )
    policy = rules()
    active = open_incidents(root)
    data = {}
    attrs = {}
    facts = {"N": {}, "P": {}}
    macro_path = payload / "source/config/instrument_macro_buckets.yaml"
    instruments = yaml.safe_load(macro_path.read_text(encoding="utf-8"))["instruments"]
    report = dict(
        cohort=last["cohort"],
        mode=last["mode"],
        open_incidents=active,
        head=read(root / "head.json"),
        rules=policy.sha256,
        books={},
        asof=asof.isoformat(),
    )
    through = last["day"]
    if formal:
        from .coverage import target

        through = min(target(asof), read(root / "registration.json")["until"])
    for book in ("N", "P"):
        state = payload / book / "state"
        portfolio = read(state / "portfolio/portfolio_book_config.json")["portfolio_id"]
        frame, check = coverage(
            state, book, portfolio, history[0]["day"], through, asof, cohort=last["cohort"]
        )
        require(check["chain"] and not check["errors"], str(check))
        timing = {r["day"]: r.get("data_on_time") for r in history}
        frame["data_valid"] = [
            timing.get(t) and timing.get(e)
            for t, e in zip(frame.plan_date, frame.execution_date, strict=True)
        ]
        if formal:
            frame["valid_forward_session"] = (
                frame.technical_pass
                & frame.chain_ok
                & frame.plan_date.isin(certified)
                & frame.execution_date.isin(certified)
                & frame.data_valid.eq(True)
                & frame.evidence.eq("automated")
            )
        data[book] = frame
        report["books"][book] = metrics(frame, policy.forward_gates, active)
        attrs[book] = attribution(
            state / "portfolio" / f"strategy_id={portfolio}", instruments, facts[book]
        )
        valid_rows = frame[qualified(frame)]
        if len(valid_rows):
            report["books"][book]["execution"] = dict(
                drift_p95=float(valid_rows.actual_target_drift.quantile(0.95)),
                mean_cash=float(valid_rows.cash_weight.mean()),
                turnover=float(valid_rows.gross_turnover.sum()),
                fees=float(valid_rows.explicit_fees.sum()),
            )
        if facts[book]:
            last_fact = facts[book][max(facts[book])]
            report["books"][book]["exposure"] = {
                k: last_fact[k]
                for k in (
                    "bucket_weights",
                    "rate_80bp_known_duration",
                    "unmapped_or_missing_duration",
                )
            }
        attrs[book].to_csv(out / f"{book}_attribution.csv", index=False)
    pairs = pair(data["N"], data["P"])
    report.update(diagnostics.compare(pairs, facts))
    report["paired"] = int(pairs.paired.sum())
    if formal:
        report["paired_return_difference"] = None
        ok = pairs[pairs.paired]
        if not ok.empty:
            report["paired_return_difference"] = float(
                (1 + ok.net_return_n).prod() - (1 + ok.net_return_p).prod()
            )
        report["send_for_review"] = (
            all(
                r["stage"] == "SAMPLE_READY"
                and r["amount_fill"] is not None
                and r["amount_fill"] >= policy.common_paper_gates["fill_ratio_watch"]
                for r in report["books"].values()
            )
            and report["paired"] >= policy.forward_gates["upgrade_sessions"]
        )
    if all(not a.empty for a in attrs.values()):
        diff = (
            attrs["N"]
            .set_index("execution_date")
            .subtract(attrs["P"].set_index("execution_date"), fill_value=0)
        )
        diff.to_csv(out / "engineering_difference.csv")
        report["gap_without_bucket"] = diagnostics.by_bucket(diff, macro_path, out)
        paired_diff = diff.loc[diff.index.isin(pairs.loc[pairs.paired, "execution_date"])]
        paired_diff.to_csv(out / "paired_difference.csv")
        if not paired_diff.empty:
            paired_diff.groupby(paired_diff.index.str[:7]).sum().to_csv(out / "paired_monthly.csv")
        sums = diff.drop(columns="residual").sum()
        report["engineering_gap"] = float(sums.sum())
        if len(sums):
            largest = sums.abs().idxmax()
            report["largest_contributor"] = largest
            report["without_largest"] = float(sums.sum() - sums[largest])
    pairs.to_csv(out / "pair.csv", index=False)
    pd.concat(data.values(), ignore_index=True).to_parquet(out / "coverage.parquet", index=False)
    dump(out / "review.json", report)
    render(out)
    return report
