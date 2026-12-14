"""Unit tests for v2 Batch B (P1): F-04 state view, F-05 fees/T+0/T+1, F-06 portfolio, F-07 gov."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.accounting import TargetWeightAccount
from etf_strategy_admission.decision.upstream_adapter import (
    UPSTREAM_SCHEMA_VERSION,
    to_upstream_admission_decision,
    validate_upstream_admission_decision,
)
from etf_strategy_admission.execution import execute_rebalance
from etf_strategy_admission.lifecycle import build_activation_plan, create_approval
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.periodic import load_period_spec, period_spec_digest
from etf_strategy_admission.portfolio import (
    PortfolioAllocator,
    PortfolioPolicy,
    PortfolioRiskLimits,
    StrategyWeightSpec,
    load_portfolio_policy,
)


def _sample_instruments() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2012-05-28",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad_equity",
                "clone_group_id": "CSI300",
                "settlement_cycle": "T+1",
            },
            {
                "security_code": "510310.SH",
                "listing_date": "2013-03-25",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad_equity",
                "clone_group_id": "CSI300",
                "settlement_cycle": "T+1",
            },
            {
                "security_code": "511010.SH",
                "listing_date": "2013-03-25",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "bond",
                "clone_group_id": "TREASURY5Y",
                "settlement_cycle": "T+0",
            },
        ]
    )


def _sample_bars(px_300: float = 4.0, px_310: float = 2.0, px_1010: float = 100.0) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"security_code": "510300.SH", "open": px_300, "close": px_300, "amount": 1e9},
            {"security_code": "510310.SH", "open": px_310, "close": px_310, "amount": 1e9},
            {"security_code": "511010.SH", "open": px_1010, "close": px_1010, "amount": 1e9},
        ]
    )


# ---------------------------------------------------------------------------
# F-04: Read-Only PortfolioStateView
# ---------------------------------------------------------------------------
def test_f04_portfolio_state_view_is_immutable_and_tracks_sessions_and_drawdown() -> None:
    instruments = _sample_instruments()
    account = TargetWeightAccount(capital_base=100_000.0)
    scenario = ExecutionScenario(
        scenario_id="base",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
        auto_size_down_for_fees=True,
    )
    res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0},
        execution_bars=_sample_bars(px_300=4.0),
        target_weights={"510300.SH": 1.0},
        current_holdings=account.holdings,
        cash=float(account.cash or 0.0),
        scenario=scenario,
        nav=100_000.0,
        instrument_master=instruments,
    )
    account.apply_execution(
        res.records, res.cash_after, res.holdings_after, instrument_master=instruments
    )
    account.close_day(
        pd.Timestamp("2026-08-03"),
        {"510300.SH": 4.4},
        {"510300.SH": 1.0},
        res.records,
        res.total_fees,
    )
    # Day 2 drops to 3.96 -> drawdown negative, holding_sessions == 2
    account.close_day(
        pd.Timestamp("2026-08-04"),
        {"510300.SH": 3.96},
        {"510300.SH": 1.0},
        pd.DataFrame(),
        0.0,
    )
    view = account.state_view(date(2026, 8, 4), {"510300.SH": 3.96})
    assert view.as_of_date == date(2026, 8, 4)
    assert view.current_drawdown < 0.0
    pos = view.positions["510300.SH"]
    assert pos.holding_sessions == 2
    assert pos.peak_price_since_entry == pytest.approx(4.4)
    assert pos.unrealized_return < 0.0
    # Positions mapping must be read-only
    with pytest.raises(TypeError):
        view.positions["510300.SH"] = pos  # type: ignore[index]


# ---------------------------------------------------------------------------
# F-05: Fee-Aware Buy Auto-Size-Down & T+0 / T+1 Settlement Cycle
# ---------------------------------------------------------------------------
def test_f05_auto_size_down_for_fees_avoids_full_buy_reject() -> None:
    instruments = _sample_instruments()
    # Legacy behavior (auto_size_down_for_fees=False) rejects full-cash buy due to fees
    legacy_scenario = ExecutionScenario(
        scenario_id="legacy",
        commission_rate=0.001,
        exchange_fee_rate=0.0005,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
        lot_size=100,
        auto_size_down_for_fees=False,
    )
    legacy_res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0},
        execution_bars=_sample_bars(px_300=4.0),
        target_weights={"510300.SH": 1.0},
        current_holdings={},
        cash=40_000.0,
        scenario=legacy_scenario,
        nav=40_000.0,
        instrument_master=instruments,
    )
    assert legacy_res.records.iloc[0]["reject_reason"] == "INSUFFICIENT_CASH"

    # New behavior shrinks by 1 lot and fills cleanly without negative cash
    smart_scenario = ExecutionScenario(
        scenario_id="smart",
        commission_rate=0.001,
        exchange_fee_rate=0.0005,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
        lot_size=100,
        auto_size_down_for_fees=True,
    )
    smart_res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0},
        execution_bars=_sample_bars(px_300=4.0),
        target_weights={"510300.SH": 1.0},
        current_holdings={},
        cash=40_000.0,
        scenario=smart_scenario,
        nav=40_000.0,
        instrument_master=instruments,
    )
    assert smart_res.records.iloc[0]["execution_status"] in {"FILLED", "PARTIAL"}
    assert smart_res.holdings_after["510300.SH"] == 9900.0
    assert smart_res.cash_after >= 0.0


def test_f05_settlement_cycle_locks_t_plus_1_and_allows_t_plus_0_roundtrip() -> None:
    instruments = _sample_instruments()
    account = TargetWeightAccount(capital_base=200_000.0)
    scenario = ExecutionScenario(
        scenario_id="t01",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
        auto_size_down_for_fees=True,
    )
    # Buy both 510300.SH (T+1) and 511010.SH (T+0) on the same session
    buy_res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="buy",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0, "511010.SH": 100.0},
        execution_bars=_sample_bars(),
        target_weights={"510300.SH": 0.5, "511010.SH": 0.5},
        current_holdings=account.holdings,
        cash=float(account.cash or 0.0),
        scenario=scenario,
        nav=200_000.0,
        instrument_master=instruments,
    )
    account.apply_execution(
        buy_res.records, buy_res.cash_after, buy_res.holdings_after, instrument_master=instruments
    )
    assert account.locked_shares.get("510300.SH", 0.0) > 0.0
    assert account.locked_shares.get("511010.SH", 0.0) == 0.0

    # Same-day sell attempt: 510300.SH blocked with T_PLUS_1_LOCKED, 511010.SH fills!
    sell_res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="sell_same_day",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0, "511010.SH": 100.0},
        execution_bars=_sample_bars(),
        target_weights={},
        current_holdings=account.holdings,
        cash=float(account.cash or 0.0),
        scenario=scenario,
        nav=200_000.0,
        instrument_master=instruments,
        locked_shares=account.locked_shares,
    )
    rec_by_code = sell_res.records.set_index("security_code")
    assert rec_by_code.loc["510300.SH", "reject_reason"] == "T_PLUS_1_LOCKED"
    assert rec_by_code.loc["511010.SH", "execution_status"] == "FILLED"

    # Next session unlocks T+1 shares
    account.on_session_start()
    assert account.locked_shares == {}


# ---------------------------------------------------------------------------
# F-06: Multi-Strategy Portfolio Aggregator & Netting
# ---------------------------------------------------------------------------
def test_f06_portfolio_allocator_caps_clone_group_and_nets_opposing_orders() -> None:
    repo = Path(__file__).parents[2]
    loaded_policy = load_portfolio_policy(repo / "config" / "portfolio_policy.yaml")
    assert loaded_policy.portfolio_id == "etf_core_all_weather_v1"

    policy = PortfolioPolicy(
        schema_version="portfolio_policy/1.0",
        portfolio_id="core_test",
        allocation_mode="static_weight",
        strategy_weights=(
            StrategyWeightSpec("sA", "v1", 0.5),
            StrategyWeightSpec("sB", "v1", 0.5),
        ),
        risk_limits=PortfolioRiskLimits(
            max_gross_exposure=0.95,
            max_single_instrument_weight=0.45,
            max_sector_weight=0.60,
            max_clone_group_weight=0.40,
            min_cash_buffer=0.05,
        ),
        breach_policy="cap_and_park_cash",
    )
    allocator = PortfolioAllocator(policy)
    instruments = _sample_instruments()

    # sA holds 100% 510300.SH (CSI300), sB holds 100% 510310.SH (CSI300) -> clone group = 1.0 > 0.40
    agg = allocator.aggregate(
        {
            ("sA", "v1"): {"510300.SH": 1.0},
            ("sB", "v1"): {"510310.SH": 1.0},
        },
        instrument_master=instruments,
    )
    assert agg.status == "CAPPED"
    assert agg.target_weights["510300.SH"] + agg.target_weights["510310.SH"] == pytest.approx(0.40)
    assert agg.cash_weight == pytest.approx(0.60)
    assert any(b.rule_id == "MAX_CLONE_GROUP_WEIGHT" for b in agg.breaches)

    # Reject policy fails closed
    reject_allocator = PortfolioAllocator(
        PortfolioPolicy(
            schema_version="portfolio_policy/1.0",
            portfolio_id="core_reject",
            allocation_mode="static_weight",
            strategy_weights=policy.strategy_weights,
            risk_limits=policy.risk_limits,
            breach_policy="reject",
        )
    )
    rej = reject_allocator.aggregate(
        {("sA", "v1"): {"510300.SH": 1.0}, ("sB", "v1"): {"510310.SH": 1.0}},
        instrument_master=instruments,
    )
    assert rej.status == "REJECTED"
    assert rej.target_weights == {}

    # Netting check: sA switches 510300->511010 while sB switches 511010->510300 => zero net trade!
    account = TargetWeightAccount(capital_base=1_000_000.0)
    account.holdings = {"510300.SH": 100_000.0, "511010.SH": 4_000.0}
    account.cash = 200_000.0
    net_agg = allocator.aggregate(
        {("sA", "v1"): {"511010.SH": 0.8}, ("sB", "v1"): {"510300.SH": 0.8}},
        instrument_master=instruments,
    )
    scenario = ExecutionScenario(
        scenario_id="net",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
    )
    net_exec = allocator.execute_net_rebalance(
        account=account,
        run_id="r_net",
        intent_id="i_net",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0, "511010.SH": 100.0},
        execution_bars=_sample_bars(),
        aggregation=net_agg,
        scenario=scenario,
        instrument_master=instruments,
    )
    assert net_exec.total_filled_notional == 0.0
    assert net_exec.total_fees == 0.0


# ---------------------------------------------------------------------------
# F-07: Governance Contracts (Approval Expiration, Period Spec, Upstream Adapter)
# ---------------------------------------------------------------------------
def test_f07_approval_expiration_and_deferral_overdue_block_activation() -> None:
    approval = create_approval(
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        from_status="shadow",
        to_status="small_live",
        decision_run_id="run_01",
        decision_sha256="abc123",
        approver="risk_committee",
        reason="passed shadow review",
        effective_from=datetime(2026, 8, 1, tzinfo=timezone.utc),
        expires_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        deferral_deadline=date(2026, 8, 20),
    )
    # Within validity window -> allowed
    ok = build_activation_plan(
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        lifecycle_status="small_live",
        desired_allocation=0.2,
        decision="Promote",
        approval=approval,
        as_of=datetime(2026, 8, 15, tzinfo=timezone.utc),
    )
    assert ok.allowed is True

    # Past deferral_deadline with open deferral -> blocked
    overdue = build_activation_plan(
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        lifecycle_status="small_live",
        desired_allocation=0.2,
        decision="Promote",
        approval=approval,
        as_of=datetime(2026, 8, 25, tzinfo=timezone.utc),
        has_open_threshold_deferral=True,
    )
    assert overdue.allowed is False
    assert "DEFERRAL_OVERDUE" in overdue.hard_blocks

    # Past expires_at -> blocked
    expired = build_activation_plan(
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        lifecycle_status="small_live",
        desired_allocation=0.2,
        decision="Promote",
        approval=approval,
        as_of=datetime(2026, 9, 2, tzinfo=timezone.utc),
    )
    assert expired.allowed is False
    assert "APPROVAL_EXPIRED" in expired.hard_blocks


def test_f07_period_spec_digest_and_upstream_admission_decision_adapter() -> None:
    repo = Path(__file__).parents[2]
    raw, digest = load_period_spec(repo / "config" / "period_spec.yaml")
    assert raw["spec_id"] == "etf_admission_standard_periods_v1"
    assert digest == period_spec_digest(repo / "config" / "period_spec.yaml")
    assert len(digest) == 64

    payload = to_upstream_admission_decision(
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        verdict="Promote",
        lifecycle_status="paper",
        decision_run_id="run_20260803",
        evidence_digests={"bundle_sha256": "deadbeef"},
        valid_until=datetime(2026, 12, 31, tzinfo=timezone.utc),
        period_spec_digest=digest,
    )
    assert payload["schema_version"] == UPSTREAM_SCHEMA_VERSION
    assert payload["evidence_digests"]["period_spec_sha256"] == digest
    validate_upstream_admission_decision(payload)

    with pytest.raises(ValueError, match="Promote verdict cannot carry"):
        to_upstream_admission_decision(
            strategy_id="etf_momentum_return",
            strategy_version="v2",
            verdict="Promote",
            lifecycle_status="paper",
            decision_run_id="run_bad",
            evidence_digests={"bundle_sha256": "deadbeef"},
            hard_blocks=["APPROVAL_EXPIRED"],
        )
