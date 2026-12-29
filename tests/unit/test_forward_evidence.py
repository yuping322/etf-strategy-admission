"""Regression tests for the independent engineering lane."""

from __future__ import annotations

from argparse import Namespace
from datetime import date

import pandas as pd
import pytest

from etf_strategy_admission.core.hashing import sha256_file
from etf_strategy_admission.data.trading_calendar import next_session
from etf_strategy_admission.runtime.paper import load_daily_config, run_daily_paper
from tools.forward.__main__ import incident, watch
from tools.forward.coverage import ROOT, ZONE, coverage
from tools.forward.evidence import dump, experiment, gaps, inventory, local_file
from tools.forward.review import metrics, pair, qualified, rules
from tools.forward.runner import run, verify


def sample(n, book="N"):
    return pd.DataFrame(
        dict(
            execution_date=pd.date_range("2026-01-01", periods=n),
            book=book,
            cohort="experiment1",
            snapshot="s",
            release="r",
            due=True,
            settled=True,
            valid_forward_session=True,
            chain_ok=True,
            data_valid=True,
            technical_pass=True,
            net_return=0.001,
        )
    )


def test_pair_and_missing():
    n, p = sample(5), sample(5, "P")
    n.loc[1, "technical_pass"] = False
    p.loc[2, "data_valid"] = False
    gates = rules().forward_gates
    assert metrics(n, gates)["consecutive"] == 3
    assert metrics(p, gates)["consecutive"] == 2
    assert metrics(p, gates)["data_validity"] == 0.8
    assert pair(n, p).paired.sum() == 3
    n.loc[3, "snapshot"] = "changed"
    assert pair(n, p).paired.sum() == 2
    p.loc[4, "cohort"] = "wrong"
    with pytest.raises(ValueError, match="mixed"):
        pair(n, p)


@pytest.mark.parametrize(
    "count,expected",
    [
        (19, "COLLECT"),
        (20, "NOTICE"),
        (59, "NOTICE"),
        (60, "REVIEW"),
        (119, "REVIEW"),
        (120, "SAMPLE_READY"),
    ],
)
def test_milestones(count, expected):
    r = metrics(sample(count), rules().forward_gates)
    assert r["stage"] == expected
    assert not r["eligible_for_upgrade"]
    assert r["amount_fill"] is None


def test_fail_closed():
    gates = rules().forward_gates
    data = sample(10)
    data.loc[3, "data_valid"] = False
    assert metrics(data, gates)["data_validity"] == 0.9
    assert metrics(data, gates, ["case"])["stage"] == "INCIDENT"
    data.loc[0, "net_return"] = -0.5
    assert metrics(data, gates)["stage"] == "KILL_REVIEW"
    data.loc[0, "net_return"] = float("inf")
    assert metrics(data, gates)["stage"] == "BLOCKED"
    assert not qualified(data)[0]
    with pytest.raises(ValueError, match="mixed"):
        qualified(pd.concat([data, data]))
    with pytest.raises(ValueError, match="ambiguous"):
        qualified(data.assign(data_valid="False"))
    assert not qualified(data.assign(evidence="engineering")).any()
    assert not qualified(data.assign(settled=False)).any()
    data = sample(100)
    data.loc[:1, "data_valid"] = False
    assert metrics(data, gates)["stage"] == "REVIEW"
    data.loc[2, "data_valid"] = False
    assert metrics(data, gates)["stage"] == "QUALITY_HOLD"


def test_missing_silent_first_day_and_bad_manifest(tmp_path):
    first = "2026-12-25"
    day = tmp_path / "portfolio/strategy_id=test/trade_date=2026-12-25"
    day.mkdir(parents=True)
    asof = pd.Timestamp("2026-12-29 09:30:00", tz=ZONE)

    def read(when):
        return coverage(tmp_path, "X", "test", first, "2026-12-28", when)[0]

    frame = read(asof)
    assert frame.due.tolist() == [True, False]
    assert frame.reason.tolist() == ["missing_plan", "missing_plan"]
    assert frame.net_return.isna().all()
    assert not read(asof - pd.Timedelta(seconds=1)).due.any()
    (day / "plan_manifest.json").write_text("{")
    assert read(asof).reason.iloc[0] == "corrupt_session"
    assert not read(asof).chain_ok.any()
    assert next_session(pd.Timestamp("2026-12-31")) == pd.Timestamp("2027-01-04")


def test_missing_watch(tmp_path):
    alerts = watch(
        tmp_path / "missing", "2026-12-25", tmp_path, pd.Timestamp("2026-12-28 09:30:00", tz=ZONE)
    )
    assert [a["reason"] for a in alerts] == ["missing_plan"] * 2


def test_member_inventory_and_path_isolation(tmp_path):
    _, configs, members = experiment()
    assert len(members) == 4
    assert set(configs) == {"N", "P"}
    df = gaps(tmp_path, date(2026, 12, 29))
    assert list(df.member_status) == ["MISSING"] * 4
    for p in ("latest/file", "../file", "/tmp/a"):
        with pytest.raises(ValueError):
            local_file(tmp_path, p)
    folder = tmp_path / df.path.iloc[0]
    folder.mkdir(parents=True)
    dump(folder / "technical_evidence_set.json", {"artifacts": {"freeze": {"path": "../bad"}}})
    assert gaps(tmp_path, date(2026, 12, 29)).iloc[0].member_status == "INVALID"


def test_conflicting_mode(tmp_path):
    cfg = load_daily_config(ROOT / "config/daily_paper_combo_n.yaml")
    with pytest.raises(ValueError, match="personal_paper and automated"):
        run_daily_paper(cfg, provider=None, registry=None, technical_evidence_set=tmp_path / "fake")


def test_incident_requires_receipt(tmp_path):
    a = Namespace(archive=tmp_path, id="p0", action="open", proof=None, reason="bad input")
    assert incident(a) == ["p0"]
    with pytest.raises(ValueError):
        incident(a)
    a.action = "resolve"
    with pytest.raises(ValueError):
        incident(a)
    a.proof = tmp_path / "receipt"
    a.proof.write_text("replay ok")
    assert incident(a) == []
    assert len(list((tmp_path / "incidents").glob("*.json"))) == 2


def test_integrity_rejects_modified_file(tmp_path):
    base = tmp_path / "days/2026-12-25"
    payload = base / "payload"
    payload.mkdir(parents=True)
    f = payload / "price"
    f.write_text("1")
    filename = base / "receipt.json"
    dump(filename, dict(day=base.name, previous="", files=inventory(payload)))
    dump(tmp_path / "head.json", dict(day=base.name, sha256=sha256_file(filename)))
    assert len(verify(tmp_path, deep=False)) == 1
    f.write_text("2")
    with pytest.raises(ValueError, match="digest"):
        verify(tmp_path, deep=False)


def test_refuse_operational_books(tmp_path):
    (tmp_path / "paper").mkdir()
    with pytest.raises(ValueError, match="separate"):
        run(tmp_path, tmp_path / "bundle", "2026-12-25", tmp_path / "evidence")


def test_policy_drift_blocked_before_new_plan(tmp_path):
    from etf_strategy_admission.runtime.paper.portfolio_layer import _run_portfolio_layer

    cfg = load_daily_config(ROOT / "config/daily_paper_combo_n.yaml")
    p = tmp_path / "portfolio"
    p.mkdir()
    dump(
        p / "portfolio_book_config.json",
        dict(portfolio_id="combo_n_core_growth_4_v1", portfolio_policy_sha256="different"),
    )
    with pytest.raises(ValueError, match="portfolio policy changed"):
        _run_portfolio_layer(
            config=cfg,
            policy_path=cfg.portfolio_policy,
            instruments=pd.DataFrame(),
            frames={},
            as_of=pd.Timestamp("2026-12-31"),
            calendar=pd.DatetimeIndex(["2026-12-31"]),
            state_root=tmp_path,
            bundle_hash="test",
            registry_hash="test",
            strategy_results=[],
        )
    assert not list(p.glob("strategy_id=*"))


def test_recovery_dates():
    from tools.forward.runner import skipped_days

    assert skipped_days("2026-12-24", "2026-12-28") == ["2026-12-25"]
    assert skipped_days("2026-12-31", "2027-01-04") == []
    with pytest.raises(ValueError):
        skipped_days("2026-12-28", "2026-12-24")


def test_status_alone_cannot_prove_personal_identity(tmp_path):
    from tools.forward.evidence import inspect_personal_baselines

    root = tmp_path / "shared/runs/test"
    root.mkdir(parents=True)
    dump(root / "run_status.json", dict(status="COMPLETE", run_id="test"))
    pd.DataFrame(
        [
            dict(
                strategy_id="s",
                strategy_version="v1",
                admission_decision="DataBlocked",
                data_status="BLOCK",
            )
        ]
    ).to_csv(root / "decision_table.csv", index=False)
    f = tmp_path / "personal-evidence/freeze/strategy_freeze_id=one"
    f.mkdir(parents=True)
    dump(
        f / "strategy_freeze.json",
        dict(
            strategy_id="s",
            strategy_version="v2",
            freeze_id="one",
            created_at="2026-12-27T23:00:00Z",
            baseline_run_sha256=sha256_file(root / "run_status.json"),
        ),
    )
    assert inspect_personal_baselines(tmp_path, date(2026, 12, 27)).empty
    r = inspect_personal_baselines(tmp_path, date(2026, 12, 28)).iloc[0]
    assert r.decisions == "v1/DataBlocked"
    assert r.issues == "unbound_status,decision_identity_mismatch"


def test_diagnostic_windows_and_episodes():
    from tools.forward.diagnostics import compare

    frame = sample(65)
    frame["slippage_return"] = -0.0002
    frame.loc[[0, 6, 59], "data_valid"] = False
    frame.loc[64, "due"] = False
    result = metrics(frame, rules().forward_gates)
    assert result["windows"] == {"20": {"valid": 19, "due": 20}, "60": {"valid": 58, "due": 60}}
    assert result["longest_valid"] == 52
    assert result["double_slippage_net"] == pytest.approx(1.0008**65 - 1)
    pairs = pair(frame, frame.assign(book="P"))
    facts = {
        k: {e: {"target": k, "filled": [], "positions": []} for e in frame.execution_date}
        for k in ("N", "P")
    }
    counts = compare(pairs, facts)
    assert counts["paired_target_episodes"] == 3
    assert counts["paired_target_days"] == 61
    assert not counts["paired_fill_days"]
