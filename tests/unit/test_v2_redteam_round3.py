"""Regression tests for Round 3 deep red-team bugfixes (R3-1 ~ R3-11)."""

from __future__ import annotations

import math
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.accounting import TargetWeightAccount
from etf_strategy_admission.cli import build_parser
from etf_strategy_admission.config import StrategyAllocation
from etf_strategy_admission.daily_paper import (
    DailyPaperConfig,
    _build_simulated_target_orders,
    _ensure_book_config,
)
from etf_strategy_admission.data.bundle import build_bundle_manifest, verify_bundle_manifest
from etf_strategy_admission.data.trading_calendar import sessions
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.forward import (
    ForwardState,
    rebuild_forward_state,
    settle_forward_plan_v4,
    write_forward_plan_v4,
)
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.paper_book import (
    replay_paper_book,
    settle_t1_session,
    write_t_session,
)
from etf_strategy_admission.portfolio import PortfolioRiskLimits, StrategyWeightSpec
from etf_strategy_admission.review.metrics import max_drawdown, metrics


def test_r3_1_forward_full_liquidation_clears_holdings(tmp_path: Path) -> None:
    """R3-1: Settling a full-liquidation session (empty holdings parquet) must clear holdings."""
    root = tmp_path / "book"
    intent1 = pd.DataFrame(
        [{"intent_id": "i1", "security_code": "510300.SH", "target_weight": 0.5}]
    )
    empty_orders = pd.DataFrame(columns=["security_code", "target_weight"])
    write_forward_plan_v4(
        root,
        trade_date="2026-08-03",
        expected_execution_date="2026-08-04",
        strategy_id="s1",
        strategy_version="v1",
        action="REBALANCE",
        plan_status="READY",
        intent=intent1,
        carried_target=pd.DataFrame(columns=["security_code", "target_weight"]),
        planned_orders=empty_orders,
        config_sha256="c1",
        data_bundle_sha256="b1",
        data_policy_id="",
        evidence_set_id="",
        freeze_id="",
        release_sha256="r1",
        known_at="2026-08-03T16:00:00+08:00",
        decision_at="2026-08-03T16:01:00+08:00",
        decision_timing_version="t_close_1601/v1",
        execution_window_start="2026-08-04T09:30:00+08:00",
        previous_settlement_sha256=None,
    )
    h1 = pd.DataFrame(
        [{"trade_date": pd.Timestamp("2026-08-04"), "security_code": "510300.SH", "shares": 1000.0}]
    )
    c1 = pd.DataFrame([{"trade_date": pd.Timestamp("2026-08-04"), "cash": 500_000.0}])
    p1 = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-04"),
                "nav_open": 1_000_000.0,
                "nav_close": 1_000_000.0,
                "nav": 1_000_000.0,
                "net_return": 0.0,
                "capital_invested": 500_000.0,
                "capital_usage": 0.5,
                "cash_weight": 0.5,
                "fill_ratio": 1.0,
            }
        ]
    )
    settle_forward_plan_v4(
        root,
        planned_date="2026-08-03",
        settlement_date="2026-08-04",
        strategy_id="s1",
        execution=pd.DataFrame(),
        holdings=h1,
        cash=c1,
        daily_pnl=p1,
    )
    st1 = rebuild_forward_state(root, "s1", 1_000_000.0)
    assert st1.holdings == {"510300.SH": 1000.0}

    # Session 2: full liquidation -> empty holdings parquet
    write_forward_plan_v4(
        root,
        trade_date="2026-08-04",
        expected_execution_date="2026-08-05",
        strategy_id="s1",
        strategy_version="v1",
        action="NO_POSITION",
        plan_status="EMPTY_SIGNAL_HOLD",
        intent=pd.DataFrame(),
        carried_target=pd.DataFrame(columns=["security_code", "target_weight"]),
        planned_orders=empty_orders,
        config_sha256="c1",
        data_bundle_sha256="b2",
        data_policy_id="",
        evidence_set_id="",
        freeze_id="",
        release_sha256="r1",
        known_at="2026-08-04T16:00:00+08:00",
        decision_at="2026-08-04T16:01:00+08:00",
        decision_timing_version="t_close_1601/v1",
        execution_window_start="2026-08-05T09:30:00+08:00",
        previous_settlement_sha256=st1.last_settlement_sha256,
    )
    empty_h = pd.DataFrame(columns=["trade_date", "security_code", "shares"])
    c2 = pd.DataFrame([{"trade_date": pd.Timestamp("2026-08-05"), "cash": 1_000_000.0}])
    p2 = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-05"),
                "nav_open": 1_000_000.0,
                "nav_close": 1_000_000.0,
                "nav": 1_000_000.0,
                "net_return": 0.0,
                "capital_invested": 0.0,
                "capital_usage": 0.0,
                "cash_weight": 1.0,
                "fill_ratio": 1.0,
            }
        ]
    )
    settle_forward_plan_v4(
        root,
        planned_date="2026-08-04",
        settlement_date="2026-08-05",
        strategy_id="s1",
        execution=pd.DataFrame(),
        holdings=empty_h,
        cash=c2,
        daily_pnl=p2,
    )
    st2 = rebuild_forward_state(root, "s1", 1_000_000.0)
    assert st2.holdings == {}
    assert st2.cash == 1_000_000.0


def test_r3_2_replay_paper_book_multi_strategy(tmp_path: Path) -> None:
    """R3-2: replay_paper_book must reconcile each strategy independently."""
    root = tmp_path / "paper_book"
    for sid, ret in (("strat_a", 0.02), ("strat_b", -0.01)):
        write_t_session(
            root,
            trade_date="2026-08-03",
            strategy_id=sid,
            strategy_version="v1",
            intent=pd.DataFrame([{"security_code": "510300.SH", "target_weight": 1.0}]),
            planned_orders=pd.DataFrame([{"security_code": "510300.SH", "notional": 100.0}]),
            config_sha256="cfg",
        )
        settle_t1_session(
            root,
            trade_date="2026-08-03",
            strategy_id=sid,
            execution=pd.DataFrame([{"security_code": "510300.SH", "filled_notional": 100.0}]),
            holdings=pd.DataFrame([{"security_code": "510300.SH", "shares": 100.0}]),
            daily_pnl=pd.DataFrame(
                [
                    {
                        "trade_date": pd.Timestamp("2026-08-04"),
                        "nav_open": 100.0,
                        "nav": 100.0 * (1.0 + ret),
                        "net_return": ret,
                    }
                ]
            ),
        )
    receipt = replay_paper_book(root)
    assert receipt["status"] == "PASS"
    assert set(receipt["strategies"].keys()) == {"strat_a", "strat_b"}
    assert math.isclose(receipt["strategies"]["strat_a"]["replay_nav_multiple"], 1.02)
    assert math.isclose(receipt["strategies"]["strat_b"]["replay_nav_multiple"], 0.99)


def test_r3_3_account_cleans_holding_sessions_without_avg_costs() -> None:
    """R3-3: Closing a position without avg_costs must clear holding_sessions & peak_prices."""
    acct = TargetWeightAccount(
        capital_base=100_000.0,
        cash=50_000.0,
        holdings={"510300.SH": 1000.0},
    )
    acct.close_day(
        pd.Timestamp("2026-08-03"),
        {"510300.SH": 50.0},
        {"510300.SH": 0.5},
        pd.DataFrame(),
        0.0,
    )
    assert acct.holding_sessions["510300.SH"] == 1
    assert acct.peak_prices["510300.SH"] == 50.0
    acct.apply_execution(pd.DataFrame(), cash_after=100_000.0, holdings_after={})
    assert "510300.SH" not in acct.holding_sessions
    assert "510300.SH" not in acct.peak_prices


def test_r3_5_book_config_and_cli_strategy_filter(tmp_path: Path) -> None:
    """R3-5: _ensure_book_config accepts full strategy list; CLI exposes --strategy."""
    s1 = StrategyAllocation("strat_a", "v1", 0.5, "p1")
    s2 = StrategyAllocation("strat_b", "v1", 0.5, "p1")
    cfg_full = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="b1",
        initial_capital=1_000_000.0,
        strategies=(s1, s2),
        scenario=ExecutionScenario(scenario_id="s"),
    )
    _ensure_book_config(tmp_path, cfg_full, book_strategies=(s1, s2))
    cfg_filtered = DailyPaperConfig(**{**cfg_full.__dict__, "strategies": (s1,)})
    _ensure_book_config(tmp_path, cfg_filtered, book_strategies=(s1, s2))

    args = build_parser().parse_args(
        ["daily-paper-run", "--config", "c.yaml", "--strategy", "strat_a"]
    )
    assert args.strategy == ["strat_a"]


def test_r3_6_simulated_target_orders_nan_close_and_multiplier() -> None:
    """R3-6: _build_simulated_target_orders handles NaN close and exposure_multiplier."""
    prices = pd.DataFrame(
        [
            {"trade_date": pd.Timestamp("2026-08-03"), "security_code": "510300.SH", "close": 4.0},
            {
                "trade_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "close": float("nan"),
            },
        ]
    )
    state = ForwardState(
        last_plan_date=None,
        last_settled_date=None,
        last_rebalance_date=None,
        last_target_snapshot=None,
        cash=60_000.0,
        holdings={"510300.SH": 10_000.0},
        nav=100_000.0,
        last_settlement_sha256=None,
        replay_sha256="x",
    )
    target = pd.DataFrame(
        [{"security_code": "510300.SH", "target_weight": 0.8, "exposure_multiplier": 0.5}]
    )
    planned = _build_simulated_target_orders(
        target,
        prices=prices,
        as_of=pd.Timestamp("2026-08-04"),
        state=state,
        scenario=ExecutionScenario(scenario_id="s"),
    )
    assert math.isfinite(float(planned.iloc[0]["t_close_nav"]))
    assert math.isclose(float(planned.iloc[0]["t_close_nav"]), 100_000.0)
    assert math.isclose(float(planned.iloc[0]["target_weight"]), 0.4)


def test_r3_8_portfolio_limits_reject_nan() -> None:
    """R3-8: StrategyWeightSpec and PortfolioRiskLimits reject NaN."""
    with pytest.raises(ValueError, match="out of"):
        StrategyWeightSpec("s1", "v1", float("nan"))
    with pytest.raises(ValueError, match="must be in"):
        PortfolioRiskLimits(max_single_instrument_weight=float("nan"))


def test_r3_9_views_naive_shanghai_known_at_and_calendar_tz() -> None:
    """R3-9: Naive Asia/Shanghai known_at does not false-trigger PIT; UTC calendar converts."""
    prices = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.1,
                "amount": 1e8,
                "known_at": "2026-08-03 15:30:00",
            }
        ]
    )
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": pd.Timestamp("2015-01-01"),
                "asset_type": "etf",
            }
        ]
    )
    view = StrategyDataView(
        prices,
        instruments,
        pd.Timestamp("2026-08-03"),
        pd.Timestamp("2026-08-03 16:00:00+08:00"),
    )
    assert len(view.prices()) == 1

    # 2026-08-03 20:00 UTC is 2026-08-04 04:00 Asia/Shanghai
    s = sessions(
        pd.Timestamp("2026-08-03T20:00:00+00:00"),
        pd.Timestamp("2026-08-03T20:00:00+00:00"),
    )
    assert list(s) == [pd.Timestamp("2026-08-04")]


def test_r3_11_metrics_zero_nav_and_bundle_corporate_actions(tmp_path: Path) -> None:
    """R3-11: metrics handles single-row/zero-NAV safely; bundle validates corporate_actions."""
    # C3: zero-NAV series represents 100% wipeout (-1.0), not 0.0 drawdown
    assert max_drawdown(pd.Series([0.0, 0.0])) == -1.0
    m = metrics(
        pd.DataFrame(
            [
                {
                    "net_return": 0.01,
                    "cash_weight": float("nan"),
                    "fill_ratio": float("nan"),
                }
            ]
        )
    )
    assert m["sortino"] == 0.0
    assert m["mean_cash_weight"] == 0.0
    assert m["fill_ratio"] == 1.0

    # Bundle manifest includes and validates corporate_actions when present
    pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": "broad",
                "tracking_index_id": "CSI300",
                "clone_group_id": "510300.SH",
            }
        ]
    ).to_parquet(tmp_path / "instrument_master.parquet", index=False)
    pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.1,
                "amount": 1e8,
            }
        ]
    ).to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "ex_date": pd.Timestamp("2026-08-03"),
                "action_type": "cash_dividend",
                "cash_per_share": 0.05,
                "split_ratio": 1.0,
            }
        ]
    ).to_parquet(tmp_path / "corporate_actions.parquet", index=False)
    manifest = build_bundle_manifest(tmp_path)
    names = {t["logical_name"] for t in manifest["tables"]}
    assert "corporate_actions" in names
    from etf_strategy_admission.data.bundle import write_bundle_manifest

    # C3: omitting price_basis defaults fail-closed to qfq_legacy and blocks corporate_actions
    write_bundle_manifest(tmp_path)
    blocked = verify_bundle_manifest(tmp_path)
    assert blocked["status"] == "BLOCK"
    assert "qfq_legacy_conflicts_with_corporate_actions" in blocked["issues"]

    # Explicit raw_with_adj_factor + adj_factor column passes verification
    pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.1,
                "amount": 1e8,
                "adj_factor": 1.0,
            }
        ]
    ).to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    (tmp_path / "bundle_manifest.yaml").unlink()
    write_bundle_manifest(tmp_path, price_basis="raw_with_adj_factor")
    assert verify_bundle_manifest(tmp_path)["status"] == "PASS"
