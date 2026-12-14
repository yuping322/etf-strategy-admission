"""Red-team hardening regression tests covering 9 deep-audit bugs (R2-1 ~ R2-9)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.data.contracts import validate_corporate_actions
from etf_strategy_admission.data.trading_calendar import load_calendar_overrides
from etf_strategy_admission.decision.upstream_adapter import to_upstream_admission_decision
from etf_strategy_admission.execution import execute_rebalance
from etf_strategy_admission.lifecycle import build_activation_plan, create_approval
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.portfolio import (
    PortfolioAllocator,
    PortfolioPolicy,
    PortfolioRiskLimits,
    StrategyWeightSpec,
)


def test_r2_1_odd_lot_full_liquidation_not_trapped_after_reverse_split() -> None:
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2012-01-01",
                "delisting_date": None,
                "asset_type": "etf",
            }
        ]
    )
    bars = pd.DataFrame(
        [{"security_code": "510300.SH", "open": 8.0, "close": 8.0, "amount": 1e9}]
    )
    scenario = ExecutionScenario(
        scenario_id="odd_lot",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
        lot_size=100,
    )
    # 50 odd-lot shares left after a 1-for-2 reverse split; target_weight=0.0 must exit cleanly!
    res = execute_rebalance(
        run_id="r",
        strategy_id="s",
        strategy_version="v1",
        intent_id="exit_odd",
        trade_date=pd.Timestamp("2026-08-05"),
        current_prices={"510300.SH": 8.0},
        execution_bars=bars,
        target_weights={},
        current_holdings={"510300.SH": 50.0},
        cash=1000.0,
        scenario=scenario,
        nav=1400.0,
        instrument_master=instruments,
    )
    assert res.records.iloc[0]["execution_status"] == "FILLED"
    assert res.holdings_after == {}
    assert res.cash_after > 1399.0


def test_r2_3_portfolio_allocator_rejects_nan_inf_and_negative_weights() -> None:
    pol = PortfolioPolicy(
        schema_version="portfolio_policy/1.0",
        portfolio_id="nan_guard",
        allocation_mode="static_weight",
        strategy_weights=(StrategyWeightSpec("s1", "v1", 1.0),),
        risk_limits=PortfolioRiskLimits(),
    )
    alloc = PortfolioAllocator(pol)
    for bad_w in (float("nan"), float("inf"), -0.1):
        with pytest.raises(ValueError, match="invalid non-finite or negative"):
            alloc.aggregate({("s1", "v1"): {"510300.SH": bad_w}})


def test_r2_6_calendar_overrides_rejects_overlapping_holiday_and_session(tmp_path: Path) -> None:
    bad_cal = tmp_path / "bad_cal.yaml"
    bad_cal.write_text(
        """
schema_version: xshg_calendar_overrides/1.0
exchange: XSHG
coverage_start: "2027-01-01"
coverage_end: "2027-12-31"
extra_holidays: ["2027-01-01"]
extra_sessions: ["2027-01-01"]
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="both extra_holidays and extra_sessions"):
        load_calendar_overrides(bad_cal)


def test_r2_7_lifecycle_mixed_tz_create_approval_and_not_yet_effective_block() -> None:
    # Mixed naive effective_from + aware expires_at must NOT raise TypeError
    appr = create_approval(
        strategy_id="s1",
        strategy_version="v1",
        from_status="shadow",
        to_status="small_live",
        decision_run_id="r1",
        decision_sha256="abc",
        approver="committee",
        reason="scheduled",
        effective_from=datetime(2026, 8, 10, 9, 30),  # naive
        expires_at=datetime(2026, 9, 10, 9, 30, tzinfo=timezone.utc),  # aware
    )
    # Activating before effective_from must be blocked
    early = build_activation_plan(
        strategy_id="s1",
        strategy_version="v1",
        lifecycle_status="small_live",
        desired_allocation=0.1,
        decision="Promote",
        approval=appr,
        as_of=datetime(2026, 8, 5, tzinfo=timezone.utc),
    )
    assert not early.allowed
    assert "APPROVAL_NOT_YET_EFFECTIVE" in early.hard_blocks


def test_r2_8_upstream_adapter_validates_lifecycle_status_and_non_empty_digests() -> None:
    with pytest.raises(ValueError, match="invalid lifecycle_status"):
        to_upstream_admission_decision(
            strategy_id="s1",
            strategy_version="v1",
            verdict="Promote",
            lifecycle_status="unknown_state",
            decision_run_id="r1",
            evidence_digests={"bundle": "abc"},
        )
    with pytest.raises(ValueError, match="empty key or value"):
        to_upstream_admission_decision(
            strategy_id="s1",
            strategy_version="v1",
            verdict="Promote",
            lifecycle_status="paper",
            decision_run_id="r1",
            evidence_digests={"bundle": "   "},
        )


def test_r2_9_corporate_actions_rejects_unparseable_ex_date() -> None:
    bad = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "ex_date": "not-a-date",
                "action_type": "cash_dividend",
                "cash_per_share": 0.1,
            }
        ]
    )
    with pytest.raises(ValueError, match="unparseable ex_date"):
        validate_corporate_actions(bad)
