"""Regression tests locking in the 6 framework & data audit fixes."""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pandas as pd

from etf_strategy_admission.data.fetchers.failover import (
    compute_multiplicative_adj_factor,
    derive_corporate_actions_from_adj_factor,
)
from etf_strategy_admission.models import DecisionContext, ExecutionScenario
from etf_strategy_admission.strategy_api import StrategyRequest, make_target_portfolio


def test_compute_multiplicative_adj_factor_is_piecewise_constant() -> None:
    prices = pd.DataFrame(
        [
            {"trade_date": "2024-01-02", "security_code": "510300.SH", "close": 4.00},
            {"trade_date": "2024-01-03", "security_code": "510300.SH", "close": 4.20},
            {"trade_date": "2024-01-04", "security_code": "510300.SH", "close": 4.10},
            {"trade_date": "2024-01-05", "security_code": "510300.SH", "close": 4.00},
            {"trade_date": "2024-01-08", "security_code": "510300.SH", "close": 2.00},
        ]
    )
    ca = pd.DataFrame(
        [
            {
                "ex_date": "2024-01-04",
                "security_code": "510300.SH",
                "action_type": "cash_dividend",
                "cash_per_share": 0.10,
                "split_ratio": 1.0,
            },
            {
                "ex_date": "2024-01-08",
                "security_code": "510300.SH",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
            },
        ]
    )
    out = compute_multiplicative_adj_factor(prices, ca)
    factors = out["adj_factor"].to_list()
    assert factors[0] == 1.0
    assert factors[1] == 1.0  # constant on non-ex-date despite +5% price move
    assert abs(factors[2] - (4.20 / 4.10)) < 1e-8  # dividend step
    assert factors[3] == factors[2]  # constant on non-ex-date
    assert abs(factors[4] - factors[3] * 2.0) < 1e-8  # 2:1 split step


def test_derive_corporate_actions_ignores_rounding_noise() -> None:
    market = pd.DataFrame(
        [
            {
                "trade_date": "2024-01-02",
                "security_code": "510300.SH",
                "close": 4.00,
                "adj_factor": 1.0000,
            },
            {
                "trade_date": "2024-01-03",
                "security_code": "510300.SH",
                "close": 4.01,
                "adj_factor": 1.0002,
            },
        ]
    )
    derived = derive_corporate_actions_from_adj_factor(market)
    assert derived.empty


def test_execution_scenario_defaults_auto_size_down_for_fees_true() -> None:
    sc = ExecutionScenario(scenario_id="default_check")
    assert sc.auto_size_down_for_fees is True


def test_make_target_portfolio_caps_auto_equal_weight_to_max_single_etf_weight() -> None:
    runtime = SimpleNamespace(
        strategy_id="test_strat",
        strategy_version="v1",
        profile_id="test_prof",
        max_single_etf_weight=0.50,
        signal_config={},
        runtime_spec_hash="hash123",
    )
    ctx = DecisionContext(
        run_id="r1",
        as_of_date=date(2024, 1, 5),
        known_cutoff=datetime(2024, 1, 5, 8, 0, tzinfo=timezone.utc),
        decision_at=datetime(2024, 1, 5, 8, 0, tzinfo=timezone.utc),
        effective_from=datetime(2024, 1, 8, 1, 30, tzinfo=timezone.utc),
        mode="backtest",
        data_snapshot_id="snap1",
    )
    ranked = pd.DataFrame(
        [
            {
                "security_code": "518880.SH",
                "sleeve": "commodity",
                "tracking_index_id": "GOLD",
                "clone_group_id": "GOLD",
                "score_raw": 0.72,
            }
        ]
    )
    req = StrategyRequest(runtime=runtime, context=ctx, data=None)  # type: ignore[arg-type]
    res = make_target_portfolio(req, ranked)
    assert len(res.intents) == 1
    assert abs(float(res.intents["target_weight"].iloc[0]) - 0.50) < 1e-12
    assert res.snapshot is not None
    assert abs(float(res.snapshot.cash_target_weight or 0.0) - 0.50) < 1e-12
