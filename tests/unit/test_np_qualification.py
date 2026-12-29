"""Synthetic, temporary inputs for the independent N/P validator."""

from __future__ import annotations

import pandas as pd
import pytest

from etf_strategy_admission.core.hashing import sha256_file
from tools.forward import qualification as q
from tools.forward.coverage import target
from tools.forward.evidence import RULES, dump, experiment, read


def source(folder, key, digest):
    folder.mkdir(parents=True)
    sid, ver, profile = key
    name = dict(strategy_id=sid, strategy_version=ver, profile_id=profile)
    base = dict(
        **name,
        run_id="fixture-only",
        reference_run_id="reference-fixture",
        rule_sha256=sha256_file(RULES),
        execution="paper_next_open_v2",
        profile_sha256=digest,
        status="COMPLETE",
        decision="PROMOTE",
    )
    for key in ["snapshot_manifest", "decision_file", "run_manifest"]:
        file = folder / f"{key}.json"
        dump(file, base)
        base[key] = file.name
        base[key + "_sha256"] = sha256_file(file)
    for key in ["expected", "actual"]:
        file = folder / f"{key}.parquet"
        pd.DataFrame(
            [dict(trade_date="2026-12-01", security_code="510300.SH", target_weight=0.50)]
        ).to_parquet(file)
        base[key + "_sha256"] = sha256_file(file)
    dump(folder / "baseline.json", base)
    dump(
        folder / "trial_census.json",
        dict(
            **name,
            trial_count_total=1,
            status="complete",
            source_evidence_id=base["reference_run_id"],
        ),
    )
    pd.DataFrame(
        [
            dict(
                trial_id="unit-01",
                run_id=base["run_id"],
                profile_id=profile,
                config_sha256=digest,
                run_manifest_sha256=base["run_manifest_sha256"],
                source_evidence_id=base["reference_run_id"],
                run_status="COMPLETE",
                start="2026-12-01",
                end="2026-12-01",
            )
        ]
    ).to_csv(folder / "trial_matrix.csv", index=False)


def test_daily_eligibility_and_identity(tmp_path):
    spec, configs, members = experiment()
    reg = dict(first="2026-12-29", cutoff=spec["observed_through"], until="2027-01-15")
    build = {"release_sha256": "f" * 64}
    policy = dict(technical_status="PASS", bundle_id="fixture", policy_id="fixture")
    for key, digest in members.items():
        folder = tmp_path.joinpath(*key)
        source(folder, key, digest)
        q.issue_member(folder, key, digest, reg, policy, build, reg["first"])
    for book, cfg in configs.items():
        loaded, loader = q.bindings(cfg, tmp_path, "test", reg["first"], build, book)
        evidence, paths = loader(loaded.technical_evidence_set)
        assert evidence["allowed"] and len(evidence["members"]) == len(cfg.strategies)
        assert read(paths["release_manifest"]) == build
        for a in loaded.strategies:
            assert read(a.forward_eligibility)["strategy_id"] == a.strategy_id
    with pytest.raises(ValueError, match="expired"):
        q.bindings(configs["N"], tmp_path, "test", "2027-01-18", build, "N")
    (folder / "trial_matrix.csv").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="hash"):
        q.bindings(configs["N"], tmp_path, "test", reg["first"], build, "N")


def test_before_first_day_and_late_baseline(tmp_path):
    key, digest = next(iter(experiment()[2].items()))
    folder = tmp_path.joinpath(*key)
    source(folder, key, digest)
    with pytest.raises(ValueError, match="census or date"):
        q.inspect_source(folder, key, digest, "2026-11-30")
    with pytest.raises(ValueError, match="retrospectively"):
        q.register(tmp_path / "old", tmp_path, "2026-12-25", "2026-12-29")


def test_daily_effective_day():
    assert target(pd.Timestamp("2026-12-28T06:59Z")) == "2026-12-25"
    assert target(pd.Timestamp("2026-12-28T07:00Z")) == "2026-12-28"


def test_changed_trial_config_rejected(tmp_path):
    key, digest = next(iter(experiment()[2].items()))
    folder = tmp_path.joinpath(*key)
    source(folder, key, digest)
    trial = folder / "trial_matrix.csv"
    trial.write_text(trial.read_text().replace(digest, "0" * 64))
    with pytest.raises(ValueError, match="baseline trial"):
        q.inspect_source(folder, key, digest, "2026-12-28")


def test_reject_damaged_transfer_before_install(tmp_path):
    from tools.forward.daily import pack, restore

    root = tmp_path / "source"
    root.mkdir()
    dump(root / "head.json", {"day": "2026-12-28"})
    transfer = tmp_path / "transfer"
    pack(root, transfer)
    target = tmp_path / "archive"
    with pytest.raises(ValueError, match="missing archive"):
        restore(target, transfer)
    assert not target.exists()
    dump(root / "registration.json", {"day": "2026-12-28"})
    pack(root, transfer)
    with pytest.raises(ValueError, match="invalid observation"):
        restore(target, transfer)
    assert not target.exists()


@pytest.mark.parametrize("value", [20270104, "2027-01-04"])
def test_integer_future_signal_cannot_pass_cutoff(tmp_path, value):
    key, digest = next(iter(experiment()[2].items()))
    folder = tmp_path.joinpath(*key)
    source(folder, key, digest)
    path = folder / "baseline.json"
    baseline = read(path)
    for name in ("expected", "actual"):
        file = folder / f"{name}.parquet"
        pd.read_parquet(file).assign(trade_date=value).to_parquet(file, index=False)
        baseline[name + "_sha256"] = sha256_file(file)
    path.unlink()
    dump(path, baseline)
    with pytest.raises(ValueError, match="signal after cutoff"):
        q.inspect_source(folder, key, digest, "2026-12-28")


def test_readiness_keeps_old_disputes_separate(tmp_path):
    from tools.forward.readiness import assess

    pd.DataFrame(
        [
            dict(
                book="personal",
                net_return=0.0,
                due=True,
                execution_date="2026-12-01",
                chain_ok=True,
                settled=True,
                valid_forward_session=True,
                technical_pass=False,
                reason="late",
                deadline="2026-12-02",
                release="old",
            )
        ]
    ).to_csv(tmp_path / "coverage.csv", index=False)
    pd.DataFrame([dict(freeze_id="old", issues="unbound_status")]).to_csv(
        tmp_path / "personal_baselines.csv", index=False
    )
    pnl = tmp_path / "pnl.parquet"
    pd.DataFrame(
        [
            dict(
                trade_date="2026-12-01",
                strategy_id="etf_momentum_return",
                strategy_version="v2",
                valid_forward_session=True,
                net_return=0.0,
            )
        ]
    ).to_parquet(pnl)
    result = assess(tmp_path, tmp_path / "absent", tmp_path / "review", pnl)
    assert result["personal_history"] == "blocked"
    assert result["np_enrollment"] == "blocked"
    assert result["disagreements"] == 1
    assert result["np_required"] == 4
