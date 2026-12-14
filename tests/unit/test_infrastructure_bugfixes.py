from __future__ import annotations

from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

from etf_strategy_admission.accounting import TargetWeightAccount, assert_accounting_invariants
from etf_strategy_admission.data.trading_calendar import sessions
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.execution.simulator import execute_rebalance
from etf_strategy_admission.intent.validation import validate_intents
from etf_strategy_admission.models import DecisionContext, ExecutionScenario
from etf_strategy_admission.review.metrics import metrics
from etf_strategy_admission.runner import _should_rebalance
from etf_strategy_admission.runtime_spec import RuntimeSpec


def _runtime(rebalance: dict[str, object] | None = None) -> RuntimeSpec:
    return RuntimeSpec(
        strategy_id="test_strat",
        strategy_version="v1",
        card_sha256="a" * 64,
        family="momentum",
        role="core",
        allocation=1.0,
        profile_id="default",
        primary_execution_model="next_open",
        allowed_execution_models=("next_open",),
        max_portfolio_weight=None,
        max_single_etf_weight=None,
        max_sleeve_weight=None,
        max_underlying_weight=None,
        risk_budget_hash="c" * 64,
        mode="research",
        signal_config={"rebalance": rebalance or {"type": "daily"}},
        universe_config={},
        profile_sha256="b" * 64,
        data_requirements_sha256="",
        strategy_entrypoint="test:fn",
        max_monthly_turnover=None,
    )


def _instruments() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "security_code": ["510300.SH", "510500.SH"],
            "listing_date": ["2015-01-01", "2015-01-01"],
            "delisting_date": [None, None],
            "asset_type": ["etf", "etf"],
            "sleeve": ["broad_style", "broad_style"],
            "tracking_index_id": ["CSI300", "CSI500"],
            "clone_group_id": [None, None],
        }
    )


def test_trading_calendar_sessions_clamps_beyond_calendar_bounds() -> None:
    result = sessions("2026-12-01", "2027-02-15")
    assert len(result) > 0
    assert result.max() <= pd.Timestamp("2026-12-31")
    assert sessions("2035-01-01", "2035-02-01").empty


def test_should_rebalance_hold_days_counts_trading_sessions_across_holiday() -> None:
    # Simulate National Day gap: 2026-09-30 -> 2026-10-09 (9 calendar days, 1 trading session)
    cal = pd.DatetimeIndex(
        [
            "2026-09-30",
            "2026-10-09",
            "2026-10-12",
            "2026-10-13",
            "2026-10-14",
            "2026-10-15",
        ]
    )
    rt = _runtime({"type": "daily", "hold_days": 5})
    prev = pd.Timestamp("2026-09-30")
    assert not _should_rebalance(rt, pd.Timestamp("2026-10-09"), prev, calendar=cal)
    assert not _should_rebalance(rt, pd.Timestamp("2026-10-14"), prev, calendar=cal)
    assert _should_rebalance(rt, pd.Timestamp("2026-10-15"), prev, calendar=cal)


def test_should_rebalance_weekly_distinguishes_same_iso_week_across_years() -> None:
    rt = _runtime({"type": "weekly"})
    prev = pd.Timestamp("2025-01-06")  # ISO (2025, 2)
    curr = pd.Timestamp("2026-01-05")  # ISO (2026, 2)
    assert prev.isocalendar().week == curr.isocalendar().week
    assert _should_rebalance(rt, curr, prev)


def test_simulator_sell_cap_recomputes_component_fees_and_matches_cash() -> None:
    scenario = ExecutionScenario(
        scenario_id="s1",
        execution_model="next_open",
        commission_rate=0.001,
        exchange_fee_rate=0.0005,
        tax_rate=0.001,
        slippage_bps=0.0,
        impact_bps=0.0,
        premium_discount_bps=5.0,
        participation_rate=1.0,
        min_trade_notional=1.0,
        lot_size=100,
    )
    # Current valuation uses price 10.0 (value = 10000), but next_open drops to 5.0
    # Target = 0 -> requested_notional = 10000 -> naive shares = 2000, capped to holdings = 1000
    bars = pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "open": [5.0],
            "close": [5.0],
            "amount": [1e9],
        }
    )
    res = execute_rebalance(
        run_id="r1",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 10.0},
        execution_bars=bars,
        target_weights={},
        current_holdings={"510300.SH": 1000.0},
        cash=0.0,
        scenario=scenario,
        nav=10_000.0,
        instrument_master=_instruments(),
    )
    row = res.records.iloc[0]
    assert row["filled_shares"] == 1000.0
    expected_notional = 5000.0
    assert np.isclose(row["commission"], expected_notional * 0.001)
    assert np.isclose(row["exchange_fee"], expected_notional * 0.0005)
    assert np.isclose(row["tax"], expected_notional * 0.001)
    assert np.isclose(row["premium_discount_cost"], expected_notional * 5.0 / 10_000)
    expected_total_cost = (
        row["commission"] + row["exchange_fee"] + row["tax"] + row["premium_discount_cost"]
    )
    assert np.isclose(res.total_fees, expected_total_cost)
    assert np.isclose(res.cash_after, expected_notional - expected_total_cost)


def test_simulator_zero_nav_and_scenario_role_schema() -> None:
    scenario = ExecutionScenario(
        scenario_id="s1",
        scenario_role="primary",
        execution_model="next_open",
        drift_threshold=0.01,
    )
    bars = pd.DataFrame(
        {"security_code": ["510300.SH"], "open": [4.0], "close": [4.0], "amount": [1e8]}
    )
    # Zero NAV should not raise ZeroDivisionError
    res_zero = execute_rebalance(
        run_id="r1",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={"510300.SH": 0.5},
        current_holdings={},
        cash=0.0,
        scenario=scenario,
        nav=0.0,
        instrument_master=_instruments(),
    )
    assert "scenario_role" in res_zero.records.columns

    # Rejected target & no-trade records include scenario_role
    res_rej = execute_rebalance(
        run_id="r1",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={"510300.SH": 1.2},
        current_holdings={},
        cash=100_000.0,
        scenario=scenario,
        nav=100_000.0,
        instrument_master=_instruments(),
    )
    assert res_rej.records.iloc[0]["scenario_role"] == "primary"


def test_accounting_fill_ratio_with_slippage_and_suspended_price_carry_forward() -> None:
    scenario = ExecutionScenario(
        scenario_id="s1",
        execution_model="next_open",
        slippage_bps=20.0,
        impact_bps=10.0,
        commission_rate=0.0003,
        lot_size=100,
    )
    bars = pd.DataFrame(
        {"security_code": ["510300.SH"], "open": [1.0], "close": [1.0], "amount": [1e9]}
    )
    account = TargetWeightAccount(capital_base=1_000_000.0)
    res = execute_rebalance(
        run_id="r1",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 1.0},
        execution_bars=bars,
        target_weights={"510300.SH": 0.5},
        current_holdings=account.holdings,
        cash=float(account.cash or 0.0),
        scenario=scenario,
        nav=1_000_000.0,
        instrument_master=_instruments(),
    )
    account.apply_execution(res.records, res.cash_after, res.holdings_after)
    row1 = account.close_day(
        pd.Timestamp("2026-08-03"),
        {"510300.SH": 1.0},
        {"510300.SH": 0.5},
        res.records,
        res.total_fees,
    )
    assert row1["fill_ratio"] <= 1.0
    # Next day 510300.SH is suspended (missing close price): should carry forward 1.0, not 0.0
    row2 = account.close_day(
        pd.Timestamp("2026-08-04"),
        {},
        {"510300.SH": 0.5},
        pd.DataFrame(),
        0.0,
    )
    assert np.isclose(float(row2["nav"]), float(row1["nav"]))
    assert_accounting_invariants(account.daily_pnl())


def test_intent_validation_rejects_inf_and_ignores_null_clone_groups() -> None:
    ctx = DecisionContext(
        run_id="r1",
        as_of_date=date(2026, 8, 3),
        known_cutoff=datetime(2026, 8, 3, 16, 0, tzinfo=timezone.utc),
        decision_at=datetime(2026, 8, 3, 16, 1, tzinfo=timezone.utc),
        effective_from=datetime(2026, 8, 4, 1, 30, tzinfo=timezone.utc),
        mode="research",
        data_snapshot_id="snap1",
    )
    base_row = {
        "run_id": "r1",
        "schema_version": "target_portfolio_intent/1.0",
        "strategy_id": "test_strat",
        "strategy_version": "v1",
        "intent_id": "i1",
        "as_of_date": date(2026, 8, 3),
        "known_at": datetime(2026, 8, 3, 16, 0, tzinfo=timezone.utc),
        "decision_at": datetime(2026, 8, 3, 16, 1, tzinfo=timezone.utc),
        "effective_from": datetime(2026, 8, 4, 1, 30, tzinfo=timezone.utc),
        "asset_type": "etf",
        "exposure_multiplier": 1.0,
        "sleeve": "broad_style",
        "tracking_index_id": "CSI300",
        "clone_group_id": None,
        "signal_instance": "sig1",
        "score_raw": 1.0,
        "score": 1.0,
        "rank_pct": 1.0,
        "gate_id": "g1",
        "gate_version": "1.0",
        "gate_state": "open",
        "rebalance_reason": "schedule",
        "source_artifact": "a",
        "source_fingerprint": "f",
        "source_quality": "ok",
    }
    # Two ETFs with null clone_group_id should NOT trigger CLONE_GROUP_OVERLAP
    ok_intents = pd.DataFrame(
        [
            {**base_row, "security_code": "510300.SH", "target_weight": 0.5},
            {**base_row, "security_code": "510500.SH", "target_weight": 0.5},
        ]
    )
    res_ok = validate_intents(
        ok_intents, runtime=_runtime(), context=ctx, instruments=_instruments()
    )
    assert res_ok.rejected.empty

    # Inf target_weight must be rejected as INVALID_WEIGHT
    inf_intents = pd.DataFrame(
        [{**base_row, "security_code": "510300.SH", "target_weight": float("inf")}]
    )
    res_inf = validate_intents(
        inf_intents, runtime=_runtime(), context=ctx, instruments=_instruments()
    )
    assert "INVALID_WEIGHT" in set(res_inf.rejected["rule_id"])


def test_strategy_data_view_handles_mixed_tz_known_at() -> None:
    prices = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-08-03")],
            "security_code": ["510300.SH"],
            "open": [4.1],
            "close": [4.2],
            "amount": [1e7],
            "known_at": ["2026-08-03 08:00:00"],  # tz-naive string
        }
    )
    view = StrategyDataView(
        prices,
        _instruments(),
        pd.Timestamp("2026-08-03"),
        pd.Timestamp("2026-08-03 16:00:00+08:00"),
    )
    assert len(view.prices()) == 1


def test_metrics_handles_total_wipeout_and_consistent_empty_schema() -> None:
    empty_res = metrics(pd.DataFrame())
    non_empty_res = metrics(pd.DataFrame({"net_return": [0.01, -0.005]}))
    assert set(empty_res.keys()) == set(non_empty_res.keys())

    wipeout = metrics(pd.DataFrame({"net_return": [-1.0, 0.0]}))
    assert wipeout["annual_return"] == -1.0
