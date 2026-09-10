from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.cli import build_parser
from etf_strategy_admission.lifecycle import (
    build_activation_plan,
    create_approval,
    persist_approval,
    validate_transition,
)
from etf_strategy_admission.lockbox import build_lockbox_from_run
from etf_strategy_admission.paper import _hash_frame
from etf_strategy_admission.paper_book import (
    PaperBookConfig,
    init_paper_book,
    replay_paper_book,
    settle_t1_session,
    write_t_session,
)
from etf_strategy_admission.trial_artifacts import build_trial_census_artifact


def _daily(date: str, net_return: float, nav_open: float, nav: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": [pd.Timestamp(date)],
            "net_return": [net_return],
            "nav_open": [nav_open],
            "nav": [nav],
        }
    )


def test_lifecycle_requires_legal_transition_and_approval(tmp_path: Path) -> None:
    validate_transition("draft", "registered")
    with pytest.raises(ValueError):
        validate_transition("draft", "scale")
    record = create_approval(
        strategy_id="s",
        strategy_version="v1",
        from_status="admission_validated",
        to_status="paper",
        decision_run_id="run1",
        decision_sha256="abc",
        approver="researcher",
        reason="paper evidence review",
        effective_from=datetime(2026, 1, 1, 9, 30),
    )
    assert persist_approval(record, tmp_path).exists()
    plan = build_activation_plan(
        strategy_id="s",
        strategy_version="v1",
        lifecycle_status="paper",
        desired_allocation=0.1,
        decision="Watch",
    )
    assert not plan.allowed
    assert "decision_watch" in plan.hard_blocks


def test_paper_book_t_t1_is_idempotent_and_replayable(tmp_path: Path) -> None:
    root = tmp_path / "book"
    init_paper_book(
        root,
        PaperBookConfig(
            book_id="book1",
            strategy_ids=("s",),
            profile_sha256="p",
            runtime_sha256="r",
            execution_contract={"model": "next_open"},
        ),
    )
    intent = pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [1.0]})
    orders = pd.DataFrame({"security_code": ["510300.SH"], "requested_notional": [100.0]})
    write_t_session(
        root,
        trade_date="2026-01-02",
        strategy_id="s",
        strategy_version="v1",
        intent=intent,
        planned_orders=orders,
        config_sha256="c",
    )
    daily = _daily("2026-01-03", 0.1, 1_000_000.0, 1_100_000.0)
    settle_t1_session(
        root,
        trade_date="2026-01-02",
        strategy_id="s",
        execution=orders.assign(execution_status="FILLED"),
        holdings=pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-03")]}),
        daily_pnl=daily,
    )
    settle_t1_session(
        root,
        trade_date="2026-01-02",
        strategy_id="s",
        execution=orders.assign(execution_status="FILLED"),
        holdings=pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-03")]}),
        daily_pnl=daily,
    )
    replay = replay_paper_book(root)
    assert replay["status"] == "PASS"
    assert replay["settled_sessions"] == 1


def test_paper_frame_hash_survives_parquet_timestamp_unit_roundtrip(tmp_path: Path) -> None:
    frame = pd.DataFrame(
        {
            "as_of_date": pd.to_datetime(["2026-01-02"]),
            "security_code": ["510300.SH"],
            "target_weight": [0.5],
        }
    )
    path = tmp_path / "frame.parquet"
    frame.to_parquet(path, index=False)
    restored = pd.read_parquet(path)
    assert _hash_frame(frame) == _hash_frame(restored)


def test_cli_exposes_t_plus_one_paper_settlement() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "paper-settle",
            "--book-root",
            "/tmp/book",
            "--trade-date",
            "2026-01-02",
            "--strategy-id",
            "s",
            "--execution",
            "/tmp/execution.parquet",
            "--holdings",
            "/tmp/holdings.parquet",
            "--daily-pnl",
            "/tmp/pnl.parquet",
        ]
    )
    assert args.command == "paper-settle"


def test_lockbox_refuses_watch_decision(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "manifest.json").write_text("{}", encoding="utf-8")
    (run / "config_snapshot.json").write_text('{"end":"2026-01-01"}', encoding="utf-8")
    (run / "data_snapshot.json").write_text("{}", encoding="utf-8")
    pd.DataFrame(
        [
            {
                "strategy_id": "s",
                "strategy_version": "v1",
                "admission_decision": "Watch",
                "equivalence_status": "pending",
                "hard_block_codes": "source_equivalence_pending",
            }
        ]
    ).to_csv(run / "decision_table.csv", index=False)
    with pytest.raises(ValueError, match="lockbox preconditions failed"):
        build_lockbox_from_run(
            run,
            strategy_id="s",
            strategy_version="v1",
            approver="researcher",
            reason="approval",
        )


def test_trial_census_requires_explicit_matrix(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="explicit trial matrix"):
        build_trial_census_artifact(
            pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-01")]}),
            output_root=tmp_path / "census",
            run_id="census_1",
            strategy_id="s",
            strategy_version="v1",
            source_evidence_id="evidence_1",
        )


def test_trial_census_artifact_is_immutable(tmp_path: Path) -> None:
    result = build_trial_census_artifact(
        pd.DataFrame(
            {
                "trial_id": ["t1", "t2"],
                "train_metric": [1.0, 0.5],
                "test_metric": [0.4, 0.2],
            }
        ),
        output_root=tmp_path / "census",
        run_id="census_1",
        strategy_id="s",
        strategy_version="v1",
        source_evidence_id="evidence_1",
    )
    assert (result / "trial_census.json").exists()
    with pytest.raises(FileExistsError):
        build_trial_census_artifact(
            pd.DataFrame({"trial_id": ["t3"]}),
            output_root=tmp_path / "census",
            run_id="census_1",
            strategy_id="s",
            strategy_version="v1",
            source_evidence_id="evidence_1",
        )


def test_cli_exposes_immutable_run_id_override() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["evaluate", "--config", "/tmp/admission.yaml", "--run-id", "rerun_20260731"]
    )
    assert args.run_id == "rerun_20260731"


def test_jk2bt_source_frequency_preflight_is_fail_closed(tmp_path: Path) -> None:
    script_path = Path(__file__).parents[2] / "scripts" / "extract_jk2bt_source_signals.py"
    spec = importlib.util.spec_from_file_location("jk2bt_source_extract", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    daily = {"510300.XSHG": pd.DataFrame(index=pd.to_datetime(["2026-01-02"]))}
    intraday = {"510300.XSHG": pd.DataFrame(index=pd.to_datetime(["2026-01-02 09:30"]))}
    assert module._input_frequency(daily) == "daily"
    assert module._input_frequency(intraday) == "intraday"
    source_file = tmp_path / "strategy.txt"
    source_file.write_text("g.unit = '30m'\n", encoding="utf-8")
    assert module._declared_source_frequency(source_file) == "30m"
