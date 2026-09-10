from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.daily_paper import _build_simulated_target_orders
from etf_strategy_admission.forward import (
    ForwardState,
    rebuild_forward_state,
    settle_forward_plan_v4,
    write_forward_plan_v4,
)
from etf_strategy_admission.models import ExecutionScenario


def _daily(date: str, nav: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": [pd.Timestamp(date)],
            "capital_usage": [0.5],
            "fill_ratio": [1.0],
            "nav": [nav],
        }
    )


def _write_plan(
    root: Path,
    date: str,
    expected: str,
    previous: str | None,
    *,
    hold: bool = False,
) -> Path:
    target = pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [1.0]})
    return write_forward_plan_v4(
        root,
        trade_date=date,
        expected_execution_date=expected,
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        action="HOLD_LAST_TARGET" if hold else "REBALANCE",
        plan_status="READY",
        intent=pd.DataFrame() if hold else target,
        carried_target=target if hold else pd.DataFrame(),
        planned_orders=pd.DataFrame(columns=["security_code", "order_semantics"]),
        config_sha256="config",
        data_bundle_sha256="bundle",
        data_policy_id="policy",
        evidence_set_id="evidence",
        freeze_id="freeze",
        release_sha256="release",
        known_at="2026-08-03T16:00:00+08:00",
        decision_at="2026-08-03T16:01:00+08:00",
        decision_timing_version="t_close_1601/v1",
        execution_window_start="2026-08-04T09:30:00+08:00",
        previous_settlement_sha256=previous,
    )


def test_v4_plan_settlement_replay_and_cache_rebuild(tmp_path: Path) -> None:
    root = tmp_path / "book"
    first = _write_plan(root, "2026-08-03", "2026-08-04", None)
    execution = pd.DataFrame({"order_semantics": ["SIMULATED_TARGET_NOTIONAL"]})
    holdings = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-08-04")],
            "security_code": ["510300.SH"],
            "shares": [1.0],
        }
    )
    cash = pd.DataFrame({"trade_date": [pd.Timestamp("2026-08-04")], "cash": [0.0]})
    settle_forward_plan_v4(
        root,
        planned_date="2026-08-03",
        settlement_date="2026-08-04",
        strategy_id="etf_momentum_return",
        execution=execution,
        holdings=holdings,
        cash=cash,
        daily_pnl=_daily("2026-08-04", 1000.0),
    )
    state = rebuild_forward_state(root, "etf_momentum_return", 1000.0)
    assert state.last_settled_date == "2026-08-04"
    assert state.holdings == {"510300.SH": 1.0}
    assert first.exists()

    second = _write_plan(
        root,
        "2026-08-04",
        "2026-08-05",
        state.last_settlement_sha256,
        hold=True,
    )
    settle_forward_plan_v4(
        root,
        planned_date="2026-08-04",
        settlement_date="2026-08-05",
        strategy_id="etf_momentum_return",
        execution=execution,
        holdings=holdings.assign(trade_date=pd.Timestamp("2026-08-05")),
        cash=cash.assign(trade_date=pd.Timestamp("2026-08-05")),
        daily_pnl=_daily("2026-08-05", 1001.0),
    )
    assert second.exists()
    cache = root / "strategy_id=etf_momentum_return" / "state_v3.json"
    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["cash"] = -1.0
    cache.write_text(json.dumps(payload), encoding="utf-8")
    rebuilt = rebuild_forward_state(root, "etf_momentum_return", 1000.0)
    assert rebuilt.cache_status == "CACHE_REBUILT"
    assert rebuilt.cash == 0.0


def test_v4_rejects_plan_after_unsettled_plan_and_hash_tampering(tmp_path: Path) -> None:
    root = tmp_path / "book"
    _write_plan(root, "2026-08-03", "2026-08-04", None)
    _write_plan(root, "2026-08-04", "2026-08-05", None)
    with pytest.raises(ValueError, match="unsettled"):
        rebuild_forward_state(root, "etf_momentum_return")

    # A single immutable plan can be replayed, but changing its target is a hard block.
    other = tmp_path / "tampered"
    _write_plan(other, "2026-08-03", "2026-08-04", None)
    target_path = (
        other
        / "strategy_id=etf_momentum_return"
        / "trade_date=2026-08-03"
        / "target_portfolio_intent.parquet"
    )
    target = pd.read_parquet(target_path)
    target.loc[0, "target_weight"] = 0.5
    target.to_parquet(target_path, index=False)
    with pytest.raises(ValueError, match="target hash"):
        rebuild_forward_state(other, "etf_momentum_return")


def test_v4_settlement_is_idempotent_and_conflicts_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "book"
    _write_plan(root, "2026-08-03", "2026-08-04", None)
    kwargs = {
        "root": root,
        "planned_date": "2026-08-03",
        "settlement_date": "2026-08-04",
        "strategy_id": "etf_momentum_return",
        "execution": pd.DataFrame({"order_semantics": ["SIMULATED_TARGET_NOTIONAL"]}),
        "holdings": pd.DataFrame({"shares": [1.0]}),
        "cash": pd.DataFrame({"cash": [0.0]}),
        "daily_pnl": _daily("2026-08-04", 1000.0),
    }
    first = settle_forward_plan_v4(**kwargs)
    second = settle_forward_plan_v4(**kwargs)
    assert first == second
    with pytest.raises(FileExistsError, match="hash conflict"):
        settle_forward_plan_v4(**{**kwargs, "daily_pnl": _daily("2026-08-04", 1001.0)})


def test_v4_rejects_legacy_state_in_same_book_root(tmp_path: Path) -> None:
    root = tmp_path / "book"
    strategy = root / "strategy_id=etf_momentum_return"
    strategy.mkdir(parents=True)
    (strategy / "state.json").write_text('{"schema_version":"paper_book_state/2.0"}')
    with pytest.raises(ValueError, match="versioned Forward 4.0 book root"):
        rebuild_forward_state(root, "etf_momentum_return")


def test_planned_orders_are_target_notional_estimates_not_broker_orders() -> None:
    target = pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [0.5]})
    prices = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-08-03")],
            "security_code": ["510300.SH"],
            "close": [4.0],
        }
    )
    state = ForwardState(None, None, None, None, 1_000_000.0, {}, 1_000_000.0, None, "r")
    scenario = ExecutionScenario(
        scenario_id="paper",
        execution_model="next_open",
        commission_rate=0.0,
        exchange_fee_rate=0.0,
        tax_rate=0.0,
        slippage_bps=0.0,
        impact_bps=0.0,
        premium_discount_bps=0.0,
        participation_rate=0.02,
        min_trade_notional=10_000.0,
        lot_size=100,
        policy_id="etf_execution_policy",
        policy_version="2.0",
    )
    orders = _build_simulated_target_orders(
        target,
        prices=prices,
        as_of=pd.Timestamp("2026-08-03"),
        state=state,
        scenario=scenario,
    )
    assert orders.loc[0, "order_semantics"] == "SIMULATED_TARGET_NOTIONAL"
    assert orders.loc[0, "estimated_target_notional"] == 500_000.0
