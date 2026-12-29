from __future__ import annotations

import pandas as pd

from etf_strategy_admission.accounting import TargetWeightAccount, assert_accounting_invariants
from etf_strategy_admission.execution import execute_rebalance
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.runner_support import fixture_provider


def test_execution_and_accounting_preserve_cash_and_nav() -> None:
    provider = fixture_provider()
    scenario = ExecutionScenario(
        scenario_id="test",
        participation_rate=0.01,
        min_trade_notional=100.0,
        lot_size=100,
    )
    bars = provider.prices("2026-01-05", "2026-01-05")
    result = execute_rebalance(
        run_id="test",
        strategy_id="fixture",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-01-05"),
        current_prices={"510300.SH": 4.0, "511880.SH": 100.0},
        execution_bars=bars,
        target_weights={"510300.SH": 0.6, "511880.SH": 0.4},
        current_holdings={},
        cash=1_000_000.0,
        scenario=scenario,
        nav=1_000_000.0,
        instrument_master=provider.instrument_master(),
    )
    assert result.total_filled_notional > 0
    assert result.cash_after >= 0
    account = TargetWeightAccount(capital_base=1_000_000.0)
    account.apply_execution(result.records, result.cash_after, result.holdings_after)
    prices = bars.set_index("security_code")["close"].to_dict()
    account.close_day(
        pd.Timestamp("2026-01-05"),
        prices,
        {"510300.SH": 0.6, "511880.SH": 0.4},
        result.records,
        result.total_fees,
    )
    daily = account.daily_pnl()
    assert_accounting_invariants(daily)
    assert float(daily.iloc[0]["nav"]) > 0


def test_rejected_buy_does_not_create_position() -> None:
    provider = fixture_provider()
    scenario = ExecutionScenario(scenario_id="reject", min_trade_notional=2_000_000.0)
    bars = provider.prices("2026-01-05", "2026-01-05")
    result = execute_rebalance(
        run_id="test",
        strategy_id="fixture",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-01-05"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={"510300.SH": 1.0},
        current_holdings={},
        cash=1_000_000.0,
        scenario=scenario,
        nav=1_000_000.0,
        instrument_master=provider.instrument_master(),
    )
    assert result.holdings_after == {}
    assert result.cash_after == 1_000_000.0
    assert result.records.iloc[0]["execution_status"] == "NO_TRADE_MIN_NOTIONAL"


def test_etf_execution_blocks_suspension_and_premium() -> None:
    provider = fixture_provider()
    scenario = ExecutionScenario(
        scenario_id="etf_policy",
        min_trade_notional=100.0,
        max_abs_premium_discount_bps=20.0,
    )
    bars = provider.prices("2026-01-05", "2026-01-05").copy()
    bars.loc[bars["security_code"].eq("510300.SH"), "suspended"] = True
    result = execute_rebalance(
        run_id="test",
        strategy_id="fixture",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-01-05"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={"510300.SH": 1.0},
        current_holdings={},
        cash=1_000_000.0,
        scenario=scenario,
        nav=1_000_000.0,
        instrument_master=provider.instrument_master(),
    )
    assert result.records.iloc[0]["reject_reason"] == "SUSPENDED"
    bars.loc[:, "suspended"] = False
    bars.loc[bars["security_code"].eq("510300.SH"), "premium_discount_bps"] = 50.0
    result = execute_rebalance(
        run_id="test",
        strategy_id="fixture",
        strategy_version="v1",
        intent_id="i2",
        trade_date=pd.Timestamp("2026-01-05"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={"510300.SH": 1.0},
        current_holdings={},
        cash=1_000_000.0,
        scenario=scenario,
        nav=1_000_000.0,
        instrument_master=provider.instrument_master(),
    )
    assert result.records.iloc[0]["reject_reason"] == "PREMIUM_TOO_HIGH"


def test_next_close_scenario_uses_close_price() -> None:
    provider = fixture_provider()
    bars = provider.prices("2026-01-05", "2026-01-05").copy()
    bars.loc[bars["security_code"].eq("510300.SH"), "open"] = 4.0
    bars.loc[bars["security_code"].eq("510300.SH"), "close"] = 4.5
    result = execute_rebalance(
        run_id="test",
        strategy_id="fixture",
        strategy_version="v1",
        intent_id="close",
        trade_date=pd.Timestamp("2026-01-05"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={"510300.SH": 1.0},
        current_holdings={},
        cash=1_000_000.0,
        scenario=ExecutionScenario(
            scenario_id="close",
            execution_model="next_close",
            min_trade_notional=100.0,
        ),
        nav=1_000_000.0,
        instrument_master=provider.instrument_master(),
    )
    assert result.records.iloc[0]["reference_price"] == 4.5


def test_cash_checks_reject_nonfinite_flows():
    import pytest

    daily = pd.DataFrame([{
        "nav": 100., "capital_usage": .5, "fill_ratio": 1., "cash_before": 100.,
        "cash_after": 50., "buy_notional": 50., "sell_notional": 0., "explicit_fees": 0.,
        "dividends": 0., "other_cash_flow": 0.,
    }])
    ledger = daily.rename(columns={
        "cash_before": "session_start_cash", "cash_after": "cash", "explicit_fees": "fees",
    })
    assert_accounting_invariants(daily, cash_ledger=ledger)
    for col in ("buy_notional", "sell_notional", "explicit_fees", "dividends", "other_cash_flow"):
        with pytest.raises(ValueError, match="non-finite"):
            assert_accounting_invariants(daily.assign(**{col: float("nan")}))
    with pytest.raises(ValueError, match="non-finite"):
        assert_accounting_invariants(daily, cash_ledger=ledger.assign(fees=float("inf")))
