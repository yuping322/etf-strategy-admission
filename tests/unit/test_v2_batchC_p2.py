"""Unit tests for v2 Batch C (P2): F-08 corporate actions & intraday trigger, F-09 locks, F-10."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.accounting import TargetWeightAccount
from etf_strategy_admission.data.contracts import validate_corporate_actions
from etf_strategy_admission.dependency.multi_source_lock import (
    load_source_locks,
    verify_strategy_source_provenance,
)
from etf_strategy_admission.execution import execute_rebalance
from etf_strategy_admission.models import ExecutionScenario, OrderIntent


# ---------------------------------------------------------------------------
# F-08: Corporate Actions (Cash Dividend & Split) + Intraday Trigger Reservation
# ---------------------------------------------------------------------------
def test_f08_cash_dividend_and_split_preserve_nav_continuity() -> None:
    account = TargetWeightAccount(capital_base=100_000.0)
    account.cash = 20_000.0
    account.holdings = {"510300.SH": 20_000.0}
    account.avg_costs = {"510300.SH": 4.0}
    account.last_prices = {"510300.SH": 4.0}
    account.previous_nav = 100_000.0

    # Ex-date cash dividend of 0.20 per share -> +4,000 cash while price drops 4.0 -> 3.80
    actions = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "ex_date": "2026-08-04",
                "action_type": "cash_dividend",
                "cash_per_share": 0.20,
                "split_ratio": 1.0,
            },
            {
                "security_code": "510300.SH",
                "ex_date": "2026-08-05",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
            },
        ]
    )
    validate_corporate_actions(actions)

    account.on_session_start()
    div = account.apply_corporate_actions(pd.Timestamp("2026-08-04"), actions)
    assert div == pytest.approx(4_000.0)
    row_div = account.close_day(
        pd.Timestamp("2026-08-04"),
        {"510300.SH": 3.80},
        {"510300.SH": 0.8},
        pd.DataFrame(),
        0.0,
    )
    # 20,000 * 3.80 + 24,000 cash = 100,000 (zero artificial NAV drop!)
    assert row_div["nav"] == pytest.approx(100_000.0)
    assert account.cash_frame().iloc[-1]["dividends"] == pytest.approx(4_000.0)

    # Next day 1-for-2 split -> shares double to 40,000, price halves 3.80 -> 1.90, avg_cost -> 2.0
    account.on_session_start()
    account.apply_corporate_actions(pd.Timestamp("2026-08-05"), actions)
    assert account.holdings["510300.SH"] == pytest.approx(40_000.0)
    assert account.avg_costs["510300.SH"] == pytest.approx(2.0)
    row_split = account.close_day(
        pd.Timestamp("2026-08-05"),
        {"510300.SH": 1.90},
        {"510300.SH": 0.8},
        pd.DataFrame(),
        0.0,
    )
    assert row_split["nav"] == pytest.approx(100_000.0)


def test_f08_intraday_trigger_stop_loss_executes_only_when_low_hits_trigger() -> None:
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2012-05-28",
                "delisting_date": None,
                "asset_type": "etf",
            }
        ]
    )
    scenario = ExecutionScenario(
        scenario_id="stop_loss_sim",
        execution_model="intraday_trigger",
        commission_rate=0.0,
        exchange_fee_rate=0.0,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
    )
    intent = OrderIntent(
        security_code="510300.SH",
        target_weight=0.0,
        trigger_type="stop_loss",
        trigger_price=3.80,
    )
    # Bar low 3.85 > 3.80 -> NOT hit
    bars_miss = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "open": 4.0,
                "high": 4.05,
                "low": 3.85,
                "close": 3.95,
                "amount": 1e9,
            }
        ]
    )
    res_miss = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="sl_miss",
        trade_date=pd.Timestamp("2026-08-04"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars_miss,
        target_weights={},
        current_holdings={"510300.SH": 10_000.0},
        cash=0.0,
        scenario=scenario,
        nav=40_000.0,
        instrument_master=instruments,
        order_intents={"510300.SH": intent},
    )
    assert res_miss.records.iloc[0]["reject_reason"] == "TRIGGER_NOT_HIT"
    assert res_miss.holdings_after["510300.SH"] == 10_000.0

    # Bar low 3.70 <= 3.80 -> hits at min(open=3.95, trigger=3.80) = 3.80
    bars_hit = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "open": 3.95,
                "high": 3.98,
                "low": 3.70,
                "close": 3.75,
                "amount": 1e9,
            }
        ]
    )
    res_hit = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="sl_hit",
        trade_date=pd.Timestamp("2026-08-04"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars_hit,
        target_weights={},
        current_holdings={"510300.SH": 10_000.0},
        cash=0.0,
        scenario=scenario,
        nav=40_000.0,
        instrument_master=instruments,
        order_intents={"510300.SH": intent},
    )
    assert res_hit.records.iloc[0]["execution_status"] in {"FILLED", "PARTIAL"}
    assert res_hit.holdings_after == {}
    assert res_hit.records.iloc[0]["execution_price"] == pytest.approx(3.80)
    assert res_hit.cash_after == pytest.approx(38_000.0)


# ---------------------------------------------------------------------------
# F-09: Multi-Source Dependency Lock Decoupling
# ---------------------------------------------------------------------------
def test_f09_multi_source_lock_verifies_declared_repo_and_blocks_mismatch() -> None:
    repo = Path(__file__).parents[2]
    locks_path = repo / "config" / "source_locks.yaml"
    raw, digest = load_source_locks(locks_path)
    assert "quant_core" in raw["repositories"]
    assert len(digest) == 64

    ok = verify_strategy_source_provenance(
        {
            "source_repo": "quant_core",
            "source_commit": "v1.0.0",
            "source_path": "strategies/etf_new.py",
            "source_digest": "a" * 64,
        },
        source_locks_path=locks_path,
    )
    assert ok["status"] == "PASS"
    assert ok["mode"] == "multi_source_lock"

    bad = verify_strategy_source_provenance(
        {
            "source_repo": "quant_core",
            "source_commit": "v9.9.9",
            "source_path": "strategies/etf_new.py",
            "source_digest": "a" * 64,
        },
        source_locks_path=locks_path,
    )
    assert bad["status"] == "BLOCK"
    assert any("source_commit_mismatch" in item for item in bad["issues"])

    # Legacy strategy without source_provenance falls back cleanly
    legacy = verify_strategy_source_provenance(None, source_locks_path=locks_path)
    assert legacy["status"] == "PASS"
