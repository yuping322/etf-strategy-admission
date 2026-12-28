from __future__ import annotations

from pathlib import Path

import pandas as pd

from etf_strategy_admission.forward import load_forward_daily_pnl
from etf_strategy_admission.paper import write_paper_session
from etf_strategy_admission.periodic import (
    review_forward_periodically,
    review_strategy_periodically,
    run_periodic_review,
)


def test_paper_session_is_idempotent(tmp_path: Path) -> None:
    intent = pd.DataFrame([{"security_code": "510300.SH", "target_weight": 1.0}])
    orders = pd.DataFrame([{"security_code": "510300.SH", "filled_notional": 100.0}])
    first = write_paper_session(
        tmp_path,
        trade_date="2026-01-05",
        strategy_id="fixture",
        strategy_version="v1",
        intent=intent,
        planned_orders=orders,
        config_sha256="config",
    )
    second = write_paper_session(
        tmp_path,
        trade_date="2026-01-05",
        strategy_id="fixture",
        strategy_version="v1",
        intent=intent,
        planned_orders=orders,
        config_sha256="config",
    )
    assert first == second


def test_periodic_review_blocks_short_forward_history() -> None:
    daily = pd.DataFrame(
        {"net_return": [0.01, -0.01], "capital_usage": [1.0, 1.0], "fill_ratio": [1.0, 1.0]}
    )
    result = review_strategy_periodically(
        daily,
        strategy_id="fixture",
        strategy_version="v1",
        min_sessions=20,
    )
    assert result.recommendation == "Watch"
    assert "forward_sessions_insufficient" in result.reasons


def test_periodic_review_run_is_immutable(tmp_path: Path) -> None:
    daily = pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-01", periods=3, freq="B"),
            "net_return": [0.01, -0.005, 0.002],
            "nav": [101.0, 100.495, 100.696],
            "nav_open": [100.0, 101.0, 100.495],
            "capital_usage": [0.5, 0.5, 0.5],
            "fill_ratio": [1.0, 1.0, 1.0],
        }
    )
    run = run_periodic_review(
        daily,
        output_root=tmp_path,
        run_id="periodic_1",
        strategy_id="s",
        strategy_version="v1",
        cadence="week",
        min_sessions=2,
    )
    assert (run / "manifest.json").exists()
    assert (run / "result.json").exists()


def test_forward_review_counts_only_valid_sessions_and_has_60_day_gate() -> None:
    daily = pd.DataFrame(
        {
            "valid_forward_session": [True] * 60 + [False] * 3,
            "net_return": [0.001] * 63,
            "fill_ratio": [1.0] * 63,
            "data_valid": [True] * 63,
        }
    )
    result = review_forward_periodically(
        daily,
        strategy_id="etf_momentum_return",
        strategy_version="v2",
    )
    assert result.recommendation == "Continue"
    assert result.board.loc[0, "valid_forward_sessions"] == 60
    assert not result.board.loc[0, "upgrade_eligible"]


def test_forward_review_blocks_drawdown_and_p0_incident() -> None:
    daily = pd.DataFrame(
        {
            "valid_forward_session": [True] * 60,
            "net_return": [0.0] * 59 + [-0.25],
            "fill_ratio": [1.0] * 60,
            "data_valid": [True] * 60,
            "incident_code": [""] * 59 + ["P0_ACCOUNTING"],
        }
    )
    result = review_forward_periodically(
        daily,
        strategy_id="etf_momentum_return",
        strategy_version="v2",
    )
    assert result.recommendation == "Degrade"
    assert "unresolved_p0_incident" in result.reasons


def test_forward_review_counts_invalid_sessions_in_quality_denominator() -> None:
    daily = pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-01", periods=80, freq="B"),
            "valid_forward_session": [True] * 60 + [False] * 20,
            "net_return": [0.001] * 80,
            "fill_ratio": [1.0] * 60 + [0.0] * 20,
            "data_valid": [True] * 60 + [False] * 20,
            "incident_code": [""] * 60 + ["DATA_BLOCKED:stale_market_data"] * 20,
            "accounting_status": ["PASS"] * 60 + ["BLOCK"] * 20,
        }
    )
    result = review_forward_periodically(
        daily,
        strategy_id="etf_momentum_return",
        strategy_version="v2",
    )
    assert result.recommendation == "Watch"
    assert result.board.loc[0, "valid_forward_sessions"] == 60
    assert result.board.loc[0, "data_validity"] == 0.75
    assert "data_validity_below_rule_minimum" in result.reasons
    assert "unresolved_p0_incident" in result.reasons


def test_forward_daily_pnl_includes_terminal_data_blocks(tmp_path: Path) -> None:
    job_root = tmp_path / "jobs" / "job_id=daily_paper_data_blocked_2026-08-03"
    job_root.mkdir(parents=True)
    (job_root / "manifest.json").write_text(
        '{"status":"DATA_BLOCKED","trade_date":"2026-08-03",'
        '"reason":"stale_market_data"}',
        encoding="utf-8",
    )
    frame = load_forward_daily_pnl(
        tmp_path / "book",
        "etf_momentum_return",
        job_root=tmp_path / "jobs",
    )
    assert len(frame) == 1
    assert not bool(frame.iloc[0]["valid_forward_session"])
    assert not bool(frame.iloc[0]["data_valid"])
    assert "stale_market_data" in frame.iloc[0]["incident_code"]


def test_missing_forward_flag_is_never_positive_and_board_excludes_replay(tmp_path: Path) -> None:
    daily = pd.DataFrame({
        "trade_date": pd.date_range("2026-08-03", periods=2),
        "net_return": [0.01, 0.9],
        "fill_ratio": [1.0, 1.0],
    })
    result = review_forward_periodically(daily, strategy_id="s", strategy_version="1")
    assert result.board.loc[0, "valid_forward_sessions"] == 0
    daily["valid_forward_session"] = [True, False]
    run = run_periodic_review(
        daily, output_root=tmp_path, run_id="measured", strategy_id="s",
        strategy_version="1", forward=True,
    )
    assert pd.read_csv(run / "longitudinal_board.csv").n_observations.sum() == 1
    assert len(pd.read_parquet(run / "input_daily_pnl.parquet")) == 2


def test_real_capture_times_override_synthetic_decision_and_on_time_labels() -> None:
    from etf_strategy_admission.runtime.state.forward import forward_exclusion

    plan = dict(
        session_id="s", evidence_class="automated", blocks=[], action="REBALANCE",
        plan_status="READY", plan_date="2026-08-07", expected_execution_date="2026-08-10",
        known_at="2026-08-07T16:00:00+08:00", decision_at="2026-08-07T16:01:00+08:00",
        execution_window_start="2026-08-10T09:30:00+08:00", created_at="2026-08-10T01:29:59Z",
    )
    settlement = dict(
        session_id="s", settlement_status="T1_SETTLED", accounting_status="PASS",
        settlement_date="2026-08-10", operational_timeliness="ON_TIME",
        created_at="2026-08-11T01:29:59Z",
    )
    assert not forward_exclusion(plan, settlement)
    assert forward_exclusion(plan, None)
    for key, bad in (
        ("created_at", "2026-08-10T01:30:00Z"),
        ("created_at", "2026-08-07T16:00:30+08:00"),
        ("created_at", "2026-08-07T20:00:00"),
        ("created_at", None),
        ("execution_window_start", "2026-08-11T09:30:00+08:00"),
        ("known_at", "2026-08-10T10:00:00+08:00"),
        ("evidence_class", "engineering"),
        ("plan_status", "MISSED_FORWARD_SESSION"),
    ):
        assert forward_exclusion({**plan, key: bad}, settlement)
    for key, bad in (
        ("created_at", "2026-08-11T01:30:00Z"),
        ("created_at", "2026-08-10T06:30:00Z"),
        ("created_at", ""),
        ("operational_timeliness", "LATE_SETTLEMENT"),
        ("accounting_status", "BLOCK"),
    ):
        assert forward_exclusion(plan, {**settlement, key: bad})
