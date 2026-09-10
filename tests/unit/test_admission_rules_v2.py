from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.evaluation import build_evaluation_freeze, validate_lifecycle_approval
from etf_strategy_admission.intent.models import (
    IntentBuildResult,
    build_intent_snapshot,
    empty_intent_frame,
)
from etf_strategy_admission.review.etf import premium_discount_board, relative_value_episode_board
from etf_strategy_admission.review.portfolio import combo_marginal_grid
from etf_strategy_admission.rules import aggregate_rule_results, load_rules


def test_intent_states_are_unambiguous() -> None:
    snapshot = build_intent_snapshot(
        empty_intent_frame(),
        strategy_id="s",
        strategy_version="v1",
        intent_id="i",
        as_of_date=pd.Timestamp("2026-01-02").date(),
        universe_snapshot_id="u",
        profile_id="p",
        runtime_spec_hash="r",
    )
    result = IntentBuildResult(empty_intent_frame(), empty_intent_frame(), snapshot=snapshot)
    assert result.status == "READY"
    assert result.snapshot is not None and result.snapshot.total_risk_target == 0
    assert (
        IntentBuildResult(empty_intent_frame(), empty_intent_frame(), status="NO_SIGNAL").status
        == "NO_REBALANCE"
    )
    with pytest.raises(ValueError, match="must not carry intents"):
        IntentBuildResult(
            pd.DataFrame({"security_code": ["A"]}), pd.DataFrame(), status="NO_REBALANCE"
        )


def test_rule_aggregation_is_fail_closed() -> None:
    assert aggregate_rule_results(["PASS"]) == "Promote"
    assert aggregate_rule_results(["WATCH", "PASS"]) == "Watch"
    assert aggregate_rule_results(["REJECT", "WATCH"]) == "Reject"
    assert aggregate_rule_results(["BLOCKED", "REJECT"]) == "DataBlocked"
    assert load_rules(Path(__file__).parents[2]).sha256


def test_product_and_relative_value_evidence_block_bad_reference() -> None:
    frame = pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-02", periods=2, freq="B"),
            "security_code": ["510300.SH", "510300.SH"],
            "close": [4.0, 4.1],
            "nav": [0.0, 4.0],
        }
    )
    board = premium_discount_board(frame)
    assert board.iloc[0]["evidence_status"] == "blocked"
    assert relative_value_episode_board(frame).iloc[0]["evidence_status"] == "blocked"


def test_diversifier_grid_uses_fixed_weights() -> None:
    dates = pd.date_range("2026-01-02", periods=3, freq="B")
    base = pd.DataFrame({"trade_date": dates, "net_return": [0.01, -0.01, 0.0]})
    candidate = pd.DataFrame({"trade_date": dates, "net_return": [0.0, 0.02, 0.01]})
    board = combo_marginal_grid(base, candidate)
    assert board["candidate_weight"].tolist() == [0.05, 0.10, 0.20]
    assert bool(board.loc[board["candidate_weight"].eq(0.10), "is_primary_weight"].iloc[0])


def test_freeze_and_activation_approval_are_separate() -> None:
    record = build_evaluation_freeze(
        run_id="r",
        strategy_id="s",
        strategy_version="v1",
        card_sha256="c",
        profile_sha256="p",
        rule_set_id="etf_decision_rules/2.0",
        rule_set_sha256="rules",
        metrics_version="etf_metrics/2.0",
        period_spec={"validation": ["2025-01-01", "2025-06-30"]},
        dependency_lock_sha256="d",
        data_snapshot_sha256="data",
    )
    assert record.freeze_id
    allowed, reasons = validate_lifecycle_approval(
        decision="Promote",
        approval=None,
        recommended_max_allocation=0.1,
        requested_allocation=0.2,
    )
    assert not allowed
    assert set(reasons) == {"lifecycle_approval_missing", "allocation_exceeds_recommendation"}
