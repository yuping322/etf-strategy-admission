"""Run with python -m tools.forward from the project root."""

from __future__ import annotations

import argparse
import fcntl
import json
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from etf_strategy_admission.core.hashing import sha256_file

from .coverage import BOOKS, ROOT, ZONE, audit, coverage, export_git, read
from .evidence import dump, experiment, gaps, inspect_personal_baselines, inventory, require
from .qualification import register
from .review import open_incidents, review
from .runner import compare_bundles, run, verify


def parse():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    for name in [
        "register",
        "audit",
        "gaps",
        "compare",
        "run",
        "verify",
        "review",
        "rehearse",
        "incident",
        "watch",
    ]:
        c = commands.add_parser(name)
        if name == "register":
            c.add_argument("--archive", type=Path, required=True)
            c.add_argument("--source", type=Path, required=True)
            c.add_argument("--first-plan", type=date.fromisoformat, required=True)
            c.add_argument("--until", type=date.fromisoformat, required=True)
        if name in ("audit", "rehearse"):
            c.add_argument("--repo", type=Path, default=ROOT)
        if name in ("audit", "review", "compare", "gaps", "watch"):
            c.add_argument("--out", type=Path, required=True)
        if name in ("run", "rehearse", "review", "verify", "incident", "watch"):
            c.add_argument("--archive", type=Path, required=True)
        if name in ("gaps", "run", "rehearse", "audit"):
            c.add_argument("--evidence", type=Path, default=ROOT / "var/evidence")
        if name in ("compare", "run", "gaps"):
            c.add_argument("--day", type=date.fromisoformat, required=True)
        if name == "audit":
            c.add_argument("--registry", type=Path, default=BOOKS)
            c.add_argument("--personal", type=Path)
        if name == "run":
            c.add_argument("--bundle", type=Path, required=True)
            c.add_argument("--recover", action="store_true")
        if name == "compare":
            c.add_argument("bundles", type=Path, nargs="+")
        if name == "watch":
            c.add_argument("--first-plan", type=date.fromisoformat, required=True)
        if name == "incident":
            c.add_argument("action", choices=["open", "resolve"])
            c.add_argument("--id", required=True)
            c.add_argument("--reason", required=True)
            c.add_argument("--proof", type=Path)
    return cli.parse_args()


def incident(a):
    root = a.archive
    require(a.id.strip() and a.reason.strip(), "missing incident details")
    with (root / ".writer.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        active = open_incidents(root)
        require((a.id in active) == (a.action == "resolve"), "invalid transition")
        require(
            a.action == "open" or (a.proof and a.proof.is_file() and a.proof.stat().st_size),
            "resolution proof required",
        )
        directory = root / "incidents"
        directory.mkdir(exist_ok=True)
        target = directory / f"{len(list(directory.glob('*.json'))):08d}.json"
        dump(
            target,
            dict(
                id=a.id,
                action=a.action,
                reason=a.reason,
                at=datetime.now(timezone.utc).isoformat(),
                proof_sha256=sha256_file(a.proof) if a.proof else None,
            ),
        )
    return open_incidents(root)


def watch(root, first, out, now):
    history = verify(root, deep=False)
    require(not history or history[0]["day"] == first, "unexpected first day")
    through = now.normalize().tz_localize(None)
    if now.hour < 15:
        through -= pd.Timedelta(days=1)
    if through < pd.Timestamp(first):
        return []
    frames = []
    for book in ("N", "P"):
        state = (
            root / "days" / (history[-1]["day"] if history else first) / "payload" / book / "state"
        )
        cfg = state / "portfolio/portfolio_book_config.json"
        sid = read(cfg)["portfolio_id"] if cfg.exists() else "unstarted"
        frame, _ = coverage(state, book, sid, first, str(through.date()), now)
        frames.append(frame)
    rows = pd.concat(frames, ignore_index=True)
    rows.to_csv(out / "watch.csv", index=False)
    return rows.loc[
        rows.reason.isin(
            [
                "missing_plan",
                "missing_settlement",
                "corrupt_session",
                "awaiting_plan",
                "blocked",
                "invalid_or_late_plan",
                "invalid_or_late_settlement",
                "missed",
            ]
        )
        | ~rows.chain_ok,
        ["book", "plan_date", "reason"],
    ].to_dict("records")


def main():
    a = parse()
    now = pd.Timestamp.now(tz=ZONE)
    if hasattr(a, "out"):
        a.out.mkdir(parents=True, exist_ok=False)
    if a.command == "register":
        print(register(a.archive, a.source, a.first_plan.isoformat(), a.until.isoformat()))
    elif a.command == "audit":
        data, checks = audit(a.repo, a.out, a.personal, a.registry)
        if a.personal:
            inspect_personal_baselines(
                a.personal.parent, date.fromisoformat(data.plan_date.max())
            ).to_csv(a.out / "personal_baselines.csv", index=False)
        gaps(a.evidence, date.fromisoformat(data.execution_date.max())).to_csv(
            a.out / "member_gaps.csv", index=False
        )
        dump(
            a.out / "manifest.json", dict(registry=sha256_file(a.registry), files=inventory(a.out))
        )
        print((a.out / "coverage_summary.md").read_text(encoding="utf-8"))
        require(all(x["chain"] and not x["errors"] for x in checks), "ledger integrity errors")
    elif a.command == "gaps":
        gaps(a.evidence, a.day).to_csv(a.out / "member_gaps.csv", index=False)
    elif a.command == "compare":
        df = compare_bundles(a.bundles, a.day.isoformat())
        df.insert(0, "source", [p.as_posix() for p in a.bundles])
        df.to_csv(a.out / "bundles.csv", index=False)
        require(df.snapshot.nunique() == 1, "different snapshots, see bundles.csv")
    elif a.command == "run":
        info = run(a.archive, a.bundle, a.day.isoformat(), a.evidence, recover=a.recover)
        print(info["cohort"], info["day"], info["mode"])
    elif a.command == "verify":
        history = verify(a.archive, deep="all")
        require(history, "empty archive")
        print(len(history), history[-1]["day"], history[-1]["cohort"])
    elif a.command == "review":
        print(json.dumps(review(a.archive, a.out, now), indent=2, allow_nan=False))
    elif a.command == "incident":
        print(incident(a))
    elif a.command == "watch":
        alerts = watch(a.archive, a.first_plan.isoformat(), a.out, now)
        print(json.dumps(alerts, allow_nan=False))
        if alerts:
            raise SystemExit(2)
    elif a.command == "rehearse":
        spec, _, _ = experiment()
        for day, rev in spec["rehearsal"].items():
            with TemporaryDirectory() as tmp:
                rel = f"bundles/bundle_date={day}"
                export_git(a.repo, rev, [rel], Path(tmp))
                record = run(a.archive, Path(tmp) / rel, day, a.evidence)
                print(day, record["cohort"], record["mode"], flush=True)
        require(len(verify(a.archive)) == len(spec["rehearsal"]), "unexpected rehearsal history")


if __name__ == "__main__":
    main()
