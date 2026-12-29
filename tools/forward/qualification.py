"""Prospective N/P research enrollment and per-day, per-profile technical evidence."""

from __future__ import annotations

import shutil
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from etf_strategy_admission.artifacts import sha256_json
from etf_strategy_admission.automated_governance import (
    build_ai_audit,
    build_automated_eligibility,
    build_automated_freeze,
    build_data_technical_policy,
    build_equivalence_audit,
    persist_ai_audit,
)
from etf_strategy_admission.core.hashing import sha256_file
from etf_strategy_admission.core.parsing import checked_session_index
from etf_strategy_admission.data.trading_calendar import next_session, sessions
from etf_strategy_admission.dependency.equivalence import compare_signal_frames

from .coverage import ZONE, at_open, read
from .evidence import (
    PIECES,
    RULES,
    dump,
    experiment,
    inventory,
    local_file,
    release,
    require,
    validate_member,
)

REGISTRATION = "registration.json"


def date_window(day):
    value = pd.Timestamp(day)
    require(len(sessions(value, value, strict_coverage=True)) == 1, "not an XSHG session")
    return value.tz_localize(ZONE) + pd.Timedelta("15h"), at_open(next_session(value))


def inspect_source(folder, key, digest, cutoff):
    """Check a real, attributed trial and its independent signal export before enrollment."""
    sid, ver, profile = key
    identity = dict(strategy_id=sid, strategy_version=ver, profile_id=profile)
    baseline = read(folder / "baseline.json")
    census = read(folder / "trial_census.json")
    for data in (baseline, census):
        require(all(data[k] == v for k, v in identity.items()), "member identity mismatch")
    require(
        baseline["status"] == "COMPLETE"
        and baseline["decision"] in ("PASS", "PROMOTE")
        and baseline["execution"] == "paper_next_open_v2"
        and baseline["profile_sha256"] == digest
        and baseline["rule_sha256"] == sha256_file(RULES),
        "baseline not eligible",
    )
    for name in ("run_manifest", "decision_file", "snapshot_manifest"):
        path = local_file(folder, baseline[name])
        require(sha256_file(path) == baseline[name + "_sha256"], "baseline source drift")
        raw = read(path)
        if name != "snapshot_manifest":
            require(
                all(raw[k] == v for k, v in identity.items())
                and raw["run_id"] == baseline["run_id"],
                "unbound baseline identity",
            )
        if name == "decision_file":
            require(raw["decision"] == baseline["decision"], "decision mismatch")
        if name == "run_manifest":
            require(
                raw["status"] == "COMPLETE"
                and all(
                    raw[k] == baseline[k]
                    for k in (
                        "profile_sha256",
                        "rule_sha256",
                        "execution",
                        "snapshot_manifest_sha256",
                    )
                ),
                "incompatible baseline manifest",
            )
    from etf_strategy_admission.governance.automated import _trial_matrix_receipt

    _, issues = _trial_matrix_receipt(folder / "trial_matrix.csv", census)
    require(
        not issues
        and census.get("trial_census_status", census.get("status"))
        in {"populated", "complete", "ok"},
        "invalid trial matrix",
    )
    trials = pd.read_csv(folder / "trial_matrix.csv", dtype=str, keep_default_na=False)
    require(
        len(trials) > 0
        and len(trials) == census["trial_count_total"]
        and not trials.trial_id.duplicated().any()
        and trials.run_status.eq("COMPLETE").all()
        and trials.source_evidence_id.eq(census["source_evidence_id"]).all()
        and (pd.to_datetime(trials.start) <= pd.to_datetime(trials.end)).all()
        and (pd.to_datetime(trials.end) <= pd.Timestamp(cutoff)).all(),
        "trial census or date mismatch",
    )
    matched = trials[
        trials.run_id.eq(baseline["run_id"])
        & trials.profile_id.eq(profile)
        & trials.config_sha256.eq(digest)
        & trials.run_manifest_sha256.eq(baseline["run_manifest_sha256"])
    ]
    require(len(matched) == 1, "baseline trial missing or ambiguous")
    exports = []
    for name in ("expected", "actual"):
        path = folder / f"{name}.parquet"
        require(sha256_file(path) == baseline[name + "_sha256"], "signal export drift")
        frame = pd.read_parquet(path)
        require(
            {"trade_date", "security_code", "target_weight"}.issubset(frame)
            and frame.security_code.fillna("").str.strip().ne("").all()
            and pd.to_numeric(frame.target_weight, errors="coerce").between(0, 1).all(),
            "invalid signal export",
        )
        dates = checked_session_index(pd.Index(frame.trade_date))
        frame["trade_date"] = dates.normalize()
        require(not frame.duplicated(["trade_date", "security_code"]).any(), "duplicate signal")
        require(
            len(frame) > 0 and (dates <= pd.Timestamp(cutoff)).all(),
            "signal after cutoff",
        )
        exports.append(frame)
    require(
        baseline["reference_run_id"] != baseline["run_id"]
        and baseline["reference_run_id"] == census["source_evidence_id"]
        and not (folder / "expected.parquet").samefile(folder / "actual.parquet"),
        "self comparison",
    )
    report = compare_signal_frames(
        *exports,
        strategy_id=sid,
        strategy_version=ver,
        source_evidence_id=census["source_evidence_id"],
    )
    require(
        report["status"] == "PASS"
        and report["weight_status"] == "PASS"
        and report["jaccard"] >= 0.99,
        "independent signal comparison failed",
    )
    return {**report, "profile_id": profile}


def register(root, source, first, until):
    spec, _, members = experiment()
    cutoff = spec["observed_through"]
    begin, _ = date_window(first)
    date_window(until)
    now = pd.Timestamp.now(tz=ZONE)
    require(cutoff < first < until and now < begin, "cannot enroll retrospectively")
    require(
        not root.exists()
        and source.is_dir()
        and not root.resolve().is_relative_to(source.resolve()),
        "new independent root required",
    )
    inventory(source)
    root.parent.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(dir=root.parent) as tmp:
        stage = Path(tmp) / "cohort"
        errors = []
        for key, digest in members.items():
            member = source.joinpath(*key)
            try:
                inspect_source(member, key, digest, cutoff)
                shutil.copytree(member, (stage / "inputs").joinpath(*key))
            except (KeyError, ValueError, TypeError, OSError) as exc:
                errors.append(f"{key[2]}: {exc}")
        require(not errors, " | ".join(errors))
        build = release()
        frozen = dict(
            schema_version="np_registration/1.0",
            first=first,
            until=until,
            cutoff=cutoff,
            inputs=inventory(stage / "inputs"),
            release=build["release_sha256"],
            registered_at=now.isoformat(),
        )
        dump(stage / REGISTRATION, frozen)
        stage.rename(root)
    return sha256_json(frozen)


def validate_registration(root, build):
    reg = read(root / REGISTRATION)
    require(
        reg["schema_version"] == "np_registration/1.0"
        and reg["inputs"] == inventory(root / "inputs")
        and reg["release"] == build["release_sha256"]
        and pd.Timestamp(reg["registered_at"]) < date_window(reg["first"])[0]
        and reg["cutoff"] < reg["first"] < reg["until"],
        "registration drift",
    )
    return reg


def issue_member(folder, key, digest, reg, policy, build, day):
    sid, ver, _ = key
    identity = dict(strategy_id=sid, strategy_version=ver)
    candidate = inspect_source(folder, key, digest, reg["cutoff"])
    paths = {k: folder / (k + ".json") for k in PIECES}
    paths["trial_matrix"] = folder / "trial_matrix.csv"
    census = read(paths["trial_census"])
    dump(paths["release_manifest"], build)
    dump(paths["candidate_report"], candidate)
    dump(paths["data_policy"], policy)
    ai = build_ai_audit(
        candidate_report=candidate,
        data_policy=policy,
        trial_census=census,
        release_manifest=build,
        trial_matrix=paths["trial_matrix"],
    )
    require(ai["audit_status"] == "PASS", "member audit blocked")
    paths["ai_audit"] = persist_ai_audit(ai, folder)
    eq = build_equivalence_audit(
        candidate, ai, **identity, source_evidence_id=census["source_evidence_id"]
    )
    dump(paths["equivalence_audit"], eq)
    common = {
        n: paths[n]
        for n in (
            "data_policy",
            "equivalence_audit",
            "trial_census",
            "trial_matrix",
            "release_manifest",
        )
    }
    freeze = build_automated_freeze(
        **identity,
        **common,
        dependency_hashes={"profile_sha256": digest},
        baseline_run=folder / "baseline.json",
        observed_through=reg["cutoff"],
        forward_start_after=(date.fromisoformat(reg["first"]) - timedelta(days=1)).isoformat(),
    )
    dump(paths["freeze"], freeze)
    elig = build_automated_eligibility(
        **identity,
        **common,
        freeze=paths["freeze"],
        ai_audit=paths["ai_audit"],
        valid_from=reg["first"],
        valid_until=reg["until"],
    )
    require(elig["allowed"] is True, f"member eligibility blocked {elig['hard_blocks']}")
    dump(paths["eligibility"], elig)
    obj = dict(
        schema_version="technical_evidence_set/1.0",
        **identity,
        status="PASS",
        evidence_class="automated",
        generation_mode="automatic",
        hard_blocks=[],
        artifacts={
            n: dict(path=str(p.relative_to(folder)), sha256=sha256_file(p))
            for n, p in paths.items()
        },
    )
    dump(
        folder / "technical_evidence_set.json",
        dict(
            obj,
            evidence_set_id=sha256_json(obj)[:20],
            created_at=pd.Timestamp.now(tz=ZONE).isoformat(),
        ),
    )
    validate_member(
        folder, key, digest, date.fromisoformat(day), build["release_sha256"], policy["bundle_id"]
    )


def prepare(root, target, bundle, build, reg, info, day):
    begin, end = date_window(day)
    require(
        reg["first"] <= day <= reg["until"]
        and begin <= pd.Timestamp.now(tz=ZONE) < end
        and info["data_on_time"],
        "outside prospective capture window",
    )
    policy = build_data_technical_policy(bundle)
    require(policy["technical_status"] == "PASS", str(policy["hard_blocks"]))
    shutil.copytree(root / "inputs", target)
    require(inventory(target) == reg["inputs"], "registration changed during copy")
    for key, digest in experiment()[2].items():
        issue_member(target.joinpath(*key), key, digest, reg, policy, build, day)
    dump(target / "registration.json", reg)


def bindings(cfg, folder, cohort, day, build, book):
    """Bind every allocation. The global document describes only the portfolio."""
    from dataclasses import replace

    members = experiment()[2]
    checked = []
    paths = []
    entries = {}
    for a in cfg.strategies:
        key = a.strategy_id, a.version, a.profile_id
        sub = folder.joinpath(*key)
        policy = read(sub / "data_policy.json")
        checked.append(
            validate_member(
                sub,
                key,
                members[key],
                date.fromisoformat(day),
                build["release_sha256"],
                policy["bundle_id"],
            )
        )
        entries[a.profile_id] = sha256_file(sub / "technical_evidence_set.json")
        paths.append(
            replace(
                a, forward_eligibility=sub / "eligibility.json", freeze_manifest=sub / "freeze.json"
            )
        )
    require(all(x == checked[0] for x in checked), "mixed daily inputs")
    portfolio = folder / f"{book}.json"
    obj = dict(
        schema_version="portfolio_eligibility/1.0",
        members=entries,
        cohort=cohort,
        day=day,
        book=book,
        policy=sha256_file(cfg.portfolio_policy),
        release=build["release_sha256"],
        evidence_class="automated",
        allowed=True,
    )
    dump(portfolio, dict(obj, evidence_set_id=sha256_json(obj)))

    def loader(path):
        data = read(path)
        require(
            path == portfolio and data == dict(obj, evidence_set_id=sha256_json(obj)),
            "portfolio certificate drift",
        )
        return data, dict(
            eligibility=portfolio,
            data_policy=sub / "data_policy.json",
            release_manifest=sub / "release_manifest.json",
        )

    return replace(
        cfg,
        mode="personal_paper",
        evidence_mode="automated",
        strategies=tuple(paths),
        technical_evidence_set=portfolio,
    ), loader


def checked_days(root, history):
    """Reconcile both books against dated credentials and the original release and input."""
    spec, configs, members = experiment()
    days = {}
    require(history[-1]["release"] == release()["release_sha256"], "use frozen review environment")
    for receipt in history:
        day = receipt["day"]
        base = root / "days" / day / "payload"
        build = read(base / "release.json")
        reg = validate_registration(root, build)
        begin, end = date_window(day)
        issued = read(base / "portfolio_day.json")
        require(
            receipt["mode"] == "automated"
            and issued["mode"] == "automated"
            and not issued["blocks"]
            and reg["first"] == history[0]["day"]
            and day <= reg["until"]
            and receipt["data_on_time"]
            and begin <= pd.Timestamp(receipt["captured_at"]) < end
            and reg == read(base / "evidence/registration.json")
            and sha256_json(reg) == receipt["member_digest"] == issued["member_digest"]
            and receipt["release"] == build["release_sha256"] == issued["release"]
            and issued["day"] == day
            and issued["cohort"] == receipt["cohort"]
            and issued["snapshot"]
            == receipt["snapshot"]
            == sha256_json(inventory(base / "bundle")),
            "unverified day",
        )
        require(
            receipt["cohort"]
            == sha256_json(
                dict(first=reg["first"], release=reg["release"], experiment=spec, registration=reg)
            )[:20],
            "wrong cohort",
        )
        for name, digest in reg["inputs"].items():
            require(
                sha256_file(local_file(base / "evidence", name)) == digest,
                "research inputs changed",
            )
        for key, digest in members.items():
            folder = (base / "evidence").joinpath(*key)
            validate_member(
                folder, key, digest, date.fromisoformat(day), reg["release"], receipt["bundle_id"]
            )
            require(
                read(folder / "data_policy.json")["bundle_manifest_sha256"]
                == sha256_file(base / "bundle/bundle_manifest.yaml"),
                "bundle not bound",
            )
        for book, cfg in configs.items():
            cert = read(base / "evidence" / f"{book}.json")
            identity = {k: v for k, v in cert.items() if k != "evidence_set_id"}
            require(
                cert["allowed"] is True
                and cert["day"] == day
                and cert["book"] == book
                and cert["policy"] == sha256_file(cfg.portfolio_policy)
                and cert["cohort"] == receipt["cohort"]
                and cert["release"] == reg["release"]
                and sha256_json(identity) == cert["evidence_set_id"],
                "certificate mismatch",
            )
            state = base / book / "state"
            pid = read(state / "portfolio/portfolio_book_config.json")["portfolio_id"]
            p = read(
                state
                / "portfolio"
                / f"strategy_id={pid}"
                / f"trade_date={day}"
                / "plan_manifest.json"
            )
            require(
                p["evidence_set_id"] == cert["evidence_set_id"]
                and p["config_sha256"] == cert["policy"]
                and p["release_sha256"] == reg["release"]
                and p["evidence_class"] == "automated",
                "portfolio identity mismatch",
            )
            for member in cfg.strategies:
                key = member.strategy_id, member.version, member.profile_id
                folder = (base / "evidence").joinpath(*key)
                require(
                    cert["members"][member.profile_id]
                    == sha256_file(folder / "technical_evidence_set.json"),
                    "wrong member certificate",
                )
                sub = read(
                    state
                    / "paper"
                    / f"strategy_id={member.strategy_id}"
                    / f"trade_date={day}"
                    / "plan_manifest.json"
                )
                require(
                    sub["freeze_id"] == read(folder / "freeze.json")["freeze_id"]
                    and sub["evidence_set_id"] == cert["evidence_set_id"]
                    and sub["data_bundle_sha256"] == p["data_bundle_sha256"]
                    and sub["evidence_class"] == "automated"
                    and not sub["blocks"],
                    "member plan mismatch",
                )
        days[day] = receipt["captured_at"]
    return days
