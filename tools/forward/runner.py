"""Independent engineering and registered research books."""

from __future__ import annotations

import fcntl
import os
import shutil
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
import yaml

from etf_strategy_admission.artifacts import sha256_json
from etf_strategy_admission.core.hashing import sha256_file
from etf_strategy_admission.data.bundle import verify_bundle_manifest
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.data.trading_calendar import next_session, sessions
from etf_strategy_admission.dependency.registry_lock import verify_registry_lock
from etf_strategy_admission.registry import discover_installed_strategy_registry
from etf_strategy_admission.runtime.paper import run_daily_paper

from .coverage import ROOT, ZONE, at_open, read, replay
from .evidence import LOCK, dump, experiment, gaps, inventory, release, require
from .qualification import REGISTRATION, bindings, date_window, prepare, validate_registration


def bundle_info(folder, day):
    files = inventory(folder)
    manifest = yaml.safe_load((folder / "bundle_manifest.yaml").read_text(encoding="utf-8"))
    required = {"instrument_master", "etf_market_daily", "corporate_actions", "nav_iopv"}
    tables = manifest["tables"]
    require(all(item["relative_path"] in files for item in tables), "unsafe bundle path")
    require(required.issubset({item["logical_name"] for item in tables}), "missing datasets")
    require(manifest["price_basis"] == "raw_with_adj_factor", "unexpected price basis")
    receipt = verify_bundle_manifest(folder)
    require(receipt["status"] == "PASS", str(receipt.get("issues")))
    prices = pd.read_parquet(folder / "etf_market_daily.parquet")
    require(str(pd.to_datetime(prices.trade_date).max().date()) == day, "wrong bundle date")
    require(not prices.duplicated(["security_code", "trade_date"]).any(), "duplicate prices")
    require(len(sessions(day, day, strict_coverage=True)) == 1, "not a session")
    created = pd.Timestamp(manifest["created_at"])
    require(created.tz is not None, "missing bundle timezone")
    start = pd.Timestamp(day, tz=ZONE) + pd.Timedelta(hours=15)
    on_time = start <= created < at_open(next_session(pd.Timestamp(day)))
    return {
        "bundle_id": manifest["bundle_id"],
        "snapshot": sha256_json(files),
        "data_on_time": bool(on_time),
    }


def compare_bundles(folders, day):
    rows = []
    for folder in folders:
        data = bundle_info(folder, day)
        ca = pd.read_parquet(folder / "corporate_actions.parquet")
        rows.append(
            dict(
                **data,
                price_file=sha256_file(folder / "etf_market_daily.parquet"),
                actions=len(ca),
                actions_file=sha256_file(folder / "corporate_actions.parquet"),
            )
        )
    return pd.DataFrame(rows)


def skipped_days(last, day):
    require(last < day, "cannot backdate a running book")
    return [str(t.date()) for t in sessions(last, day, strict_coverage=True)[1:-1]]


def verify(root, deep=True):
    previous = ""
    result = []
    folders = sorted((root / "days").glob("*"))
    for folder in folders:
        require(
            not folder.is_symlink() and not (folder / "payload").is_symlink(),
            "unexpected symlink in archive",
        )
        record = read(folder / "receipt.json")
        require(
            record["day"] == folder.name and record["previous"] == previous, "day chain mismatch"
        )
        require(record["files"] == inventory(folder / "payload"), "archive digest mismatch")
        if result:
            require(
                result[-1]["cohort"] == record["cohort"]
                and skipped_days(result[-1]["day"], folder.name) == record.get("recovery", []),
                "gap or cohort drift",
            )
        if deep and (deep == "all" or folder == folders[-1]):
            observed = {}
            for book in ("N", "P"):
                state = folder / "payload" / book / "state"
                for kind in ("portfolio", "paper"):
                    for p in (state / kind).glob("strategy_id=*"):
                        rebuilt = replay(p, record["capital"])
                        observed[book + "/" + p.name] = rebuilt.replay_sha256
                        require(
                            rebuilt.replay_sha256 == record["replay"][book + "/" + p.name],
                            "replay mismatch",
                        )
            require(
                observed == record["replay"] and len(observed) == 9, "missing or extra accounts"
            )
        previous = sha256_file(folder / "receipt.json")
        result.append(record)
    require(
        not result or read(root / "head.json") == dict(day=result[-1]["day"], sha256=previous),
        "archive head mismatch",
    )
    require(result or not (root / "head.json").exists(), "missing archive")
    return result


def execute(book, cfg, state, folder, provider, registry, day, cohort, release_sha, loader=None):
    cfg = replace(
        cfg,
        book_id=f"shadow_{book}_{cohort}",
        release_id="shadow_" + cohort,
        release_sha256=release_sha,
        state_dir=state,
        report_dir=folder / "reports",
    )
    job = run_daily_paper(
        cfg,
        provider=provider,
        technical_evidence_loader=loader,
        registry=registry,
        target_date=day,
        data_bundle_root=folder.parent / "bundle",
    )
    require(job.get("status") == "PASS", f"{book} {day}: {job.get('status')} {job.get('reason')}")
    require(job["trade_date"] == job["data_latest_date"] == day, "incorrect job date")
    policy = yaml.safe_load(cfg.portfolio_policy.read_text(encoding="utf-8"))
    ids = [("portfolio", policy["portfolio_id"])] + [
        ("paper", a.strategy_id) for a in cfg.strategies
    ]
    replayed = {}
    for kind, sid in ids:
        p = state / kind / f"strategy_id={sid}"
        plan = read(p / f"trade_date={day}" / "plan_manifest.json")
        require(
            plan["evidence_class"] == cfg.evidence_mode
            and plan["release_sha256"] == release_sha
            and plan["data_bundle_sha256"] == job["bundle_sha256"]
            and plan["expected_execution_date"]
            == next_session(pd.Timestamp(day)).date().isoformat()
            and plan["plan_date"] == day
            and not plan["blocks"],
            "invalid plan",
        )
        rebuilt = replay(p, cfg.initial_capital)
        replayed[book + "/" + p.name] = rebuilt.replay_sha256
    return replayed


def run(root, bundle, day, evidence, *, recover=False):
    root = root.resolve()
    bundle = bundle.resolve()
    require(
        not root.is_relative_to(bundle) and "latest" not in bundle.parts, "invalid input location"
    )
    require(
        not any(
            k in os.environ for k in ("ETF_ADMISSION_RELEASE_ID", "ETF_ADMISSION_RELEASE_SHA256")
        ),
        "unexpected release overrides",
    )
    require(
        not any((root / name).exists() for name in ("state", "portfolio", "paper", ".git")),
        "archive must be separate from operational state",
    )
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        attempts = root / "attempts"
        attempts.mkdir(exist_ok=True)
        attempt = attempts / uuid.uuid4().hex
        dump(
            attempt.with_suffix(".start"), dict(day=day, at=datetime.now(timezone.utc).isoformat())
        )
        try:
            result = run_locked(root, bundle, day, evidence, recover)
        except Exception as exc:
            dump(attempt.with_suffix(".failed"), dict(day=day, reason=str(exc)))
            raise
        dump(attempt.with_suffix(".pass"), dict(day=day, cohort=result["cohort"]))
        return result


def run_locked(root, bundle, day, evidence, recover):
    spec, configs, _ = experiment()
    build = release()
    sha = build["release_sha256"]
    info = bundle_info(bundle, day)
    members = gaps(evidence, pd.Timestamp(day).date(), sha, info["bundle_id"])
    evidence_hash = sha256_json(members.to_dict("records"))
    history = verify(root, deep=False)
    reg = validate_registration(root, build) if (root / REGISTRATION).exists() else None
    mode = "automated" if reg else "engineering"
    first = reg["first"] if reg else history[0]["day"] if history else day
    if reg:
        require(reg["cutoff"] == spec["observed_through"], "observation cutoff mismatch")
        evidence_hash = sha256_json(reg)
        require(history or day == first, "missed registered opening, start a new cohort")
    cohort = sha256_json(dict(first=first, release=sha, experiment=spec, registration=reg))[:20]
    days = root / "days"
    days.mkdir(exist_ok=True)
    for past in history:
        require(past["cohort"] == cohort, "new release requires a new root")
        require(past["mode"] == mode, "cannot change evidence class")
        if past["day"] == day:
            require(
                past["snapshot"] == info["snapshot"] and past.get("member_digest") == evidence_hash,
                "conflicting daily input",
            )
            return past
    prev = None
    missing = []
    if history:
        last = history[-1]["day"]
        missing = skipped_days(last, day)
        require(not missing or recover, "missing previous session, inspect before --recover")
        prev = days / last
    with TemporaryDirectory(dir=root) as stage:
        base = Path(stage) / "stage"
        payload = base / "payload"
        shared = payload / "bundle"
        shutil.copytree(bundle, shared)
        require(info["snapshot"] == sha256_json(inventory(shared)), "bundle changed")
        dump(payload / "release.json", build)
        for name in build["files"]:
            target = payload / "source" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, target)
            require(sha256_file(target) == build["files"][name], "release changed")
        if reg:
            prepare(root, payload / "evidence", shared, build, reg, info, day)
            members = gaps(payload / "evidence", pd.Timestamp(day).date(), sha, info["bundle_id"])
            require(members.member_status.eq("CHECKED").all(), "incomplete daily evidence")
        members.to_csv(payload / "member_gaps.csv", index=False)
        dump(
            payload / "portfolio_day.json",
            dict(
                schema_version="portfolio_forward/1.0",
                experiment_id=spec["experiment_id"],
                day=day,
                first_plan=first,
                cohort=cohort,
                snapshot=info["snapshot"],
                release=sha,
                member_digest=evidence_hash,
                books={
                    name: {
                        "policy": sha256_file(cfg.portfolio_policy),
                        "members": [
                            [m.strategy_id, m.version, m.profile_id, m.allocation]
                            for m in cfg.strategies
                        ],
                    }
                    for name, cfg in configs.items()
                },
                mode=mode,
                blocks=[]
                if reg
                else [
                    "ENGINEERING_ONLY",
                    *(["MEMBER_EVIDENCE"] if not members.member_status.eq("CHECKED").all() else []),
                    *(["OBSERVATION_CUTOFF"] if day <= spec["observed_through"] else []),
                ],
            ),
        )
        replayed = {}
        for book, cfg in configs.items():
            provider = ParquetETFProvider(shared, require_manifest=True)
            registry = discover_installed_strategy_registry(provider.instrument_master())
            check = verify_registry_lock(LOCK, registry, project_root=ROOT)
            require(check["status"] == "PASS", str(check["issues"])[:400])
            folder = payload / book
            state = folder / "state"
            if prev:
                shutil.copytree(prev / "payload" / book / "state", state)
            loader = None
            if reg:
                cfg, loader = bindings(cfg, payload / "evidence", cohort, day, build, book)
            replayed.update(
                execute(book, cfg, state, folder, provider, registry, day, cohort, sha, loader)
            )
            for t in missing:
                for kind in ("portfolio", "paper"):
                    for account in (state / kind).glob("strategy_id=*"):
                        source = account / f"trade_date={t}"
                        missed = read(source / "plan_manifest.json")
                        require(
                            missed["plan_status"] == "MISSED_FORWARD_SESSION"
                            and missed["evidence_class"] == "engineering"
                            and (source / "settlement_manifest.json").exists(),
                            "recovery wrote a historical signal or failed to settle",
                        )
        require(info["snapshot"] == sha256_json(inventory(shared)), "snapshot mutated")
        require(sha == release()["release_sha256"], "release drift during execution")
        record = dict(
            recovery=missing,
            member_digest=evidence_hash,
            captured_at=datetime.now(timezone.utc).isoformat(),
            day=day,
            cohort=cohort,
            mode=mode,
            release=sha,
            previous=sha256_file(prev / "receipt.json") if prev else "",
            **info,
            replay=replayed,
            files=inventory(payload),
            capital=configs["N"].initial_capital,
        )
        if reg:
            require(
                pd.Timestamp(record["captured_at"]) < date_window(day)[1],
                "missed publication window",
            )
        dump(base / "receipt.json", record)
        head = Path(stage) / "head.json"
        dump(head, dict(day=day, sha256=sha256_file(base / "receipt.json")))
        base.rename(days / day)
        head.replace(root / "head.json")
        return record
