"""Unit tests for C1 paper FSM, ledger, forward v4, and paper_book fixes (Phase 0 + Phase 1)."""

from __future__ import annotations

import fcntl
import json
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import etf_strategy_admission.daily_paper as daily_paper
from etf_strategy_admission.config import StrategyAllocation
from etf_strategy_admission.daily_paper import (
    DailyPaperConfig,
    _run_one_isolated,
    _run_portfolio_layer,
    _settle_one_v4,
    _to_utc_series,
    load_daily_config,
    run_daily_paper,
)
from etf_strategy_admission.data.fixture_provider import FixtureProvider
from etf_strategy_admission.forward import (
    ForwardState,
    ForwardStateCorruptionError,
    load_forward_daily_pnl,
    read_forward_target,
    rebuild_forward_state,
    session_path,
    settle_forward_plan_v4,
    write_forward_plan_v4,
)
from etf_strategy_admission.intent.models import (
    IntentBuildResult,
    build_intent_snapshot,
    empty_intent_frame,
)
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.paper import write_paper_session
from etf_strategy_admission.paper_book import (
    PaperBookConfig,
    forward_state,
    init_paper_book,
    replay_paper_book,
    settle_forward_plan,
    settle_t1_session,
    write_forward_plan,
    write_t_session,
)
from etf_strategy_admission.registry import discover_installed_strategy_registry
from etf_strategy_admission.runner_support import fixture_provider


def _scenario() -> ExecutionScenario:
    return ExecutionScenario(
        scenario_id="paper_next_open_v2",
        execution_model="next_open",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        slippage_bps=1.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
        lot_size=100,
        policy_id="etf_execution_policy",
        policy_version="2.0",
    )


def _base_config(
    tmp_path: Path, source: Path, *, hard_risk_blocks: bool = True
) -> DailyPaperConfig:
    return DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="test_c1_fsm",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="etf_momentum_return",
                version="v2",
                allocation=1.0,
                profile_id="analysis_v2_v2",
                required=True,
            ),
        ),
        scenario=_scenario(),
        universe_memberships=source / "config" / "universe_memberships.yaml",
        strategy_timeout_seconds=15,
        hard_risk_blocks=hard_risk_blocks,
    )


def _provider_through(date: str) -> FixtureProvider:
    provider = fixture_provider()
    prices = provider.price_panel.copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    return FixtureProvider(
        provider.instruments,
        prices.loc[prices["trade_date"].le(pd.Timestamp(date))].copy(),
    )


def _sample_instruments() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "name": "HS300 ETF",
                "asset_type": "ETF",
                "exchange": "SH",
                "listing_date": pd.Timestamp("2015-01-01"),
                "delisting_date": pd.NaT,
                "lot_size": 100,
                "settlement_cycle": "T+1",
                "sleeve": "broad_equity",
                "tracking_index_id": "000300.SH",
                "clone_group_id": "hs300",
            },
            {
                "security_code": "510500.SH",
                "name": "ZZ500 ETF",
                "asset_type": "ETF",
                "exchange": "SH",
                "listing_date": pd.Timestamp("2015-01-01"),
                "delisting_date": pd.NaT,
                "lot_size": 100,
                "settlement_cycle": "T+1",
                "sleeve": "broad_equity",
                "tracking_index_id": "000905.SH",
                "clone_group_id": "zz500",
            },
        ]
    )


def _sample_prices(
    *,
    suspend_510300_on_t1: bool = False,
    zero_close_only: bool = False,
) -> pd.DataFrame:
    t_prev = pd.Timestamp("2026-07-31")
    t0 = pd.Timestamp("2026-08-03")
    t1 = pd.Timestamp("2026-08-04")
    rows = [
        {
            "trade_date": t_prev,
            "security_code": "510300.SH",
            "open": 4.0,
            "high": 4.1,
            "low": 3.9,
            "close": 4.0,
            "volume": 1_000_000.0,
            "amount": 4_000_000.0,
            "is_suspended": False,
        },
        {
            "trade_date": t_prev,
            "security_code": "510500.SH",
            "open": 5.0,
            "high": 5.1,
            "low": 4.9,
            "close": 5.0,
            "volume": 1_000_000.0,
            "amount": 5_000_000.0,
            "is_suspended": False,
        },
        {
            "trade_date": t0,
            "security_code": "510300.SH",
            "open": 4.0,
            "high": 4.1,
            "low": 3.9,
            "close": 4.0,
            "volume": 1_000_000.0,
            "amount": 4_000_000.0,
            "is_suspended": False,
        },
        {
            "trade_date": t0,
            "security_code": "510500.SH",
            "open": 5.0,
            "high": 5.1,
            "low": 4.9,
            "close": 5.0,
            "volume": 1_000_000.0,
            "amount": 5_000_000.0,
            "is_suspended": False,
        },
        {
            "trade_date": t1,
            "security_code": "510300.SH",
            "open": float("nan") if suspend_510300_on_t1 else 4.2,
            "high": float("nan") if suspend_510300_on_t1 else 4.3,
            "low": float("nan") if suspend_510300_on_t1 else 4.1,
            "close": 0.0 if (suspend_510300_on_t1 or zero_close_only) else 4.25,
            "volume": 0.0 if suspend_510300_on_t1 else 1_000_000.0,
            "amount": 0.0 if suspend_510300_on_t1 else 4_200_000.0,
            "is_suspended": suspend_510300_on_t1,
        },
        {
            "trade_date": t1,
            "security_code": "510500.SH",
            "open": 5.1,
            "high": 5.2,
            "low": 5.0,
            "close": 5.15,
            "volume": 1_000_000.0,
            "amount": 5_100_000.0,
            "is_suspended": False,
        },
    ]
    return pd.DataFrame(rows)


def _write_plan(
    root: Path,
    *,
    trade_date: str = "2026-08-03",
    expected: str = "2026-08-04",
    strategy_id: str = "s1",
    action: str = "REBALANCE",
    plan_status: str = "READY",
    intent: pd.DataFrame | None = None,
    carried: pd.DataFrame | None = None,
    previous: str | None = None,
    evidence_class: str = "engineering",
    blocks: list[str] | None = None,
) -> Path:
    default_target = pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [0.8]})
    return write_forward_plan_v4(
        root,
        trade_date=trade_date,
        expected_execution_date=expected,
        strategy_id=strategy_id,
        strategy_version="v1",
        action=action,
        plan_status=plan_status,
        intent=default_target if intent is None else intent,
        carried_target=default_target if carried is None else carried,
        planned_orders=pd.DataFrame(columns=["security_code", "target_weight"]),
        config_sha256="cfg",
        data_bundle_sha256="bnd",
        data_policy_id="pol",
        evidence_set_id="ev",
        freeze_id="frz",
        release_sha256="rel",
        known_at=f"{trade_date}T16:00:00+08:00",
        decision_at=f"{trade_date}T16:01:00+08:00",
        decision_timing_version="t_close_1601/v1",
        execution_window_start=f"{expected}T09:30:00+08:00",
        previous_settlement_sha256=previous,
        evidence_class=evidence_class,
        blocks=blocks,
    )


# ---------------------------------------------------------------------------
# 1. Non-rebalance / blocked day T+1 must have ZERO execution (MTM only)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("action", "plan_status"),
    [
        ("HOLD_LAST_TARGET", "NOT_SCHEDULED"),
        ("HOLD_LAST_TARGET", "BLOCKED_SIGNAL"),
        ("HOLD_LAST_TARGET", "EMPTY_SIGNAL_HOLD"),
        ("HOLD_LAST_TARGET", "READY"),
        ("REBALANCE", "BLOCKED_SIGNAL"),
        ("NO_POSITION", "NOT_SCHEDULED"),
    ],
)
def test_non_rebalance_and_blocked_sessions_execute_zero_trades(
    tmp_path: Path, action: str, plan_status: str
) -> None:
    source = Path(__file__).parents[2]
    config = _base_config(tmp_path, source)
    root = tmp_path / "paper"
    alloc = StrategyAllocation(strategy_id="s1", version="v1", allocation=1.0, profile_id="p")

    if action == "NO_POSITION":
        holdings: dict[str, float] = {}
        cash = 1_000_000.0
        nav = 1_000_000.0
        carried = pd.DataFrame(columns=["security_code", "target_weight"])
        intent = pd.DataFrame(columns=["security_code", "target_weight"])
    else:
        # Hold 100,000 shares of 510300.SH (~40% weight vs 80% carried target -> would trade if
        # executed!)
        holdings = {"510300.SH": 100_000.0}
        cash = 600_000.0
        nav = 1_000_000.0
        carried = pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [0.8]})
        intent = (
            carried
            if action == "REBALANCE"
            else pd.DataFrame(columns=["security_code", "target_weight"])
        )

    plan_dir = _write_plan(
        root,
        strategy_id="s1",
        action=action,
        plan_status=plan_status,
        intent=intent,
        carried=carried,
    )
    state = ForwardState(
        last_plan_date="2026-08-03",
        last_settled_date=None,
        last_rebalance_date="2026-08-01" if holdings else None,
        last_target_snapshot="snap" if holdings else None,
        cash=cash,
        holdings=holdings,
        nav=nav,
        last_settlement_sha256=None,
        replay_sha256="r",
    )
    res = _settle_one_v4(
        config,
        alloc,
        root,
        state,
        plan_session=plan_dir,
        settlement_date=pd.Timestamp("2026-08-04"),
        prices=_sample_prices(),
        instruments=_sample_instruments(),
    )
    assert res["fees"] == 0.0
    assert res["filled_notional"] == 0.0
    exec_df = pd.read_parquet(plan_dir / "execution.parquet")
    assert exec_df.empty
    rebuilt = rebuild_forward_state(root, "s1", 1_000_000.0)
    assert dict(rebuilt.holdings) == holdings


# ---------------------------------------------------------------------------
# 2. Explicit liquidation (LIQUIDATE_TO_CASH) & suspended ETF last_prices recovery
# ---------------------------------------------------------------------------
def _use_session_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    dates = iter(("03", "04", "04", "05"))
    monkeypatch.setattr(
        "etf_strategy_admission.runtime.state.forward._created_at",
        lambda: f"2026-08-{next(dates)}T20:00:00+08:00",
    )


@pytest.mark.parametrize("late_plan", [False, True])
def test_explicit_liquidate_to_cash_settles_holdings_to_cash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_plan: bool,
) -> None:
    if late_plan:
        monkeypatch.setattr(
            "etf_strategy_admission.runtime.state.forward._created_at",
            lambda: "2026-08-04T20:00:00+08:00",
        )
    else:
        _use_session_clock(monkeypatch)
    source = Path(__file__).parents[2]
    config = _base_config(tmp_path, source)
    root = tmp_path / "paper"
    alloc = StrategyAllocation(strategy_id="s1", version="v1", allocation=1.0, profile_id="p")

    plan_dir = _write_plan(
        root,
        strategy_id="s1",
        action="LIQUIDATE_TO_CASH",
        plan_status="READY",
        intent=pd.DataFrame(columns=["security_code", "target_weight"]),
        carried=pd.DataFrame(columns=["security_code", "target_weight"]),
        evidence_class="official",
    )
    assert read_forward_target(plan_dir).empty
    state = ForwardState(
        last_plan_date="2026-08-03",
        last_settled_date=None,
        last_rebalance_date="2026-08-01",
        last_target_snapshot="snap",
        cash=600_000.0,
        holdings={"510300.SH": 100_000.0},
        nav=1_000_000.0,
        last_settlement_sha256=None,
        replay_sha256="r",
    )
    res = _settle_one_v4(
        config,
        alloc,
        root,
        state,
        plan_session=plan_dir,
        settlement_date=pd.Timestamp("2026-08-04"),
        prices=_sample_prices(),
        instruments=_sample_instruments(),
    )
    assert res["filled_notional"] > 0
    rebuilt = rebuild_forward_state(root, "s1", 1_000_000.0)
    assert rebuilt.holdings == {}
    assert rebuilt.cash > 1_000_000.0
    pnl = load_forward_daily_pnl(root, "s1", 1_000_000.0)
    assert len(pnl) == 1
    assert json.loads((plan_dir / "settlement_manifest.json").read_text())[
        "operational_timeliness"
    ] == "ON_TIME"
    assert bool(pnl["valid_forward_session"].all()) == (not late_plan)


def test_suspended_etf_recovers_last_prices_without_nav_collapse(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    config = _base_config(tmp_path, source)
    root = tmp_path / "paper"
    alloc = StrategyAllocation(strategy_id="s1", version="v1", allocation=1.0, profile_id="p")

    plan_dir = _write_plan(
        root,
        strategy_id="s1",
        action="HOLD_LAST_TARGET",
        plan_status="NOT_SCHEDULED",
        intent=pd.DataFrame(columns=["security_code", "target_weight"]),
        carried=pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [0.7]}),
    )
    state = ForwardState(
        last_plan_date="2026-08-03",
        last_settled_date=None,
        last_rebalance_date="2026-08-01",
        last_target_snapshot="snap",
        cash=300_000.0,
        holdings={"510300.SH": 175_000.0},  # 700,000 MV at 4.0 -> 70% of NAV
        nav=1_000_000.0,
        last_settlement_sha256=None,
        replay_sha256="r",
    )
    # 510300.SH is suspended on T+1 (open=NaN, close=0.0): must fall back to T0 close 4.0
    res = _settle_one_v4(
        config,
        alloc,
        root,
        state,
        plan_session=plan_dir,
        settlement_date=pd.Timestamp("2026-08-04"),
        prices=_sample_prices(suspend_510300_on_t1=True),
        instruments=_sample_instruments(),
    )
    assert res["nav"] == pytest.approx(1_000_000.0)
    assert res["pretrade_nav_open"] == pytest.approx(1_000_000.0)


def test_zero_close_falls_back_to_same_day_open_price(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    config = _base_config(tmp_path, source)
    root = tmp_path / "paper"
    alloc = StrategyAllocation(strategy_id="s1", version="v1", allocation=1.0, profile_id="p")

    plan_dir = _write_plan(
        root,
        strategy_id="s1",
        action="HOLD_LAST_TARGET",
        plan_status="NOT_SCHEDULED",
        intent=pd.DataFrame(columns=["security_code", "target_weight"]),
        carried=pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [0.7]}),
    )
    state = ForwardState(
        last_plan_date="2026-08-03",
        last_settled_date=None,
        last_rebalance_date="2026-08-01",
        last_target_snapshot="snap",
        cash=300_000.0,
        holdings={"510300.SH": 175_000.0},
        nav=1_000_000.0,
        last_settlement_sha256=None,
        replay_sha256="r",
    )
    # Valid T+1 open=4.2, zero close=0.0 -> must use 4.2, not 0.0
    res = _settle_one_v4(
        config,
        alloc,
        root,
        state,
        plan_session=plan_dir,
        settlement_date=pd.Timestamp("2026-08-04"),
        prices=_sample_prices(zero_close_only=True),
        instruments=_sample_instruments(),
    )
    assert res["nav"] == pytest.approx(300_000.0 + 175_000.0 * 4.2)


# ---------------------------------------------------------------------------
# 3. IPC >64KB payload (no pipe deadlock) & timeout kill()
# ---------------------------------------------------------------------------
def _huge_payload_run_one(**kwargs: Any) -> dict[str, Any]:
    alloc = kwargs["allocation"]
    return {
        "strategy_id": alloc.strategy_id,
        "version": alloc.version,
        "status": "PASS",
        "blob": "x" * 200_000,  # > 64KB OS pipe buffer
    }


def _hanging_run_one(**kwargs: Any) -> dict[str, Any]:
    time.sleep(30)
    return {"status": "PASS"}


def test_isolated_worker_handles_large_payload_without_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(__file__).parents[2]
    config = replace(_base_config(tmp_path, source), strategy_timeout_seconds=10)
    res = _run_one_isolated(
        _worker_fn=_huge_payload_run_one,
        config=config,
        allocation=config.strategies[0],
        provider=None,
        registry=None,
        instruments=pd.DataFrame(),
        frames={},
        as_of=pd.Timestamp("2026-08-03"),
        calendar=pd.DatetimeIndex([pd.Timestamp("2026-08-03")]),
        state_root=tmp_path / "state",
        bundle_hash="b",
        registry_hash="r",
    )
    assert res["status"] == "PASS"
    assert len(res["blob"]) == 200_000


def test_isolated_worker_timeout_terminates_and_kills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(__file__).parents[2]
    config = replace(_base_config(tmp_path, source), strategy_timeout_seconds=1)
    res = _run_one_isolated(
        _worker_fn=_hanging_run_one,
        config=config,
        allocation=config.strategies[0],
        provider=None,
        registry=None,
        instruments=pd.DataFrame(),
        frames={},
        as_of=pd.Timestamp("2026-08-03"),
        calendar=pd.DatetimeIndex([pd.Timestamp("2026-08-03")]),
        state_root=tmp_path / "state",
        bundle_hash="b",
        registry_hash="r",
    )
    assert res["status"] == "FAILED"
    assert any("TimeoutError" in b for b in res["blocks"])


# ---------------------------------------------------------------------------
# 4. DATA_BLOCKED interception, hard_risk_blocks=True, [F2-1], [F1-5], [F1-2]
# ---------------------------------------------------------------------------
@pytest.mark.requires_strategy_lab
def test_data_blocked_result_intercepted_and_overall_is_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(__file__).parents[2]
    config = _base_config(tmp_path, source)
    assert config.hard_risk_blocks is True

    def _blocked_eval(strategy: Any, request: Any) -> IntentBuildResult:
        return IntentBuildResult(
            intents=empty_intent_frame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("MISSING_INTRADAY_BARS",),
        )

    monkeypatch.setattr(daily_paper, "_evaluate_strategy", _blocked_eval)
    # Run _run_one directly to test DATA_BLOCKED handling & idempotent rerun [F2-1]
    provider = _provider_through("2026-08-03")
    prices = provider.price_panel.copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    cal = pd.DatetimeIndex([pd.Timestamp("2026-08-03"), pd.Timestamp("2026-08-04")])
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True)
    res1 = daily_paper._run_one(
        config=config,
        allocation=config.strategies[0],
        provider=provider,
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        instruments=provider.instruments,
        frames={"etf_market_daily": prices},
        as_of=pd.Timestamp("2026-08-03"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b",
        registry_hash="r",
    )
    assert res1["status"] == "BLOCKED_DATA"
    assert res1["health"]["plan_status"] == "BLOCKED_SIGNAL"
    assert "strategy_data_blocked:MISSING_INTRADAY_BARS" in res1["blocks"]

    # Idempotent rerun [F2-1]: status must be BLOCKED_DATA (not plan_status "BLOCKED_SIGNAL"),
    # and plan_status must live in health["plan_status"].
    res2 = daily_paper._run_one(
        config=config,
        allocation=config.strategies[0],
        provider=provider,
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        instruments=provider.instruments,
        frames={"etf_market_daily": prices},
        as_of=pd.Timestamp("2026-08-03"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b",
        registry_hash="r",
    )
    assert res2["phase"] == "IDEMPOTENT"
    assert res2["status"] == "BLOCKED_DATA"
    assert res2["health"]["plan_status"] == "BLOCKED_SIGNAL"


@pytest.mark.requires_strategy_lab
def test_strategy_explicit_cash_snapshot_maps_to_liquidate_to_cash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(__file__).parents[2]
    config = _base_config(tmp_path, source)
    provider = _provider_through("2026-08-03")
    prices = provider.price_panel.copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    cal = pd.DatetimeIndex([pd.Timestamp("2026-08-03"), pd.Timestamp("2026-08-04")])
    state_root = tmp_path / "state"
    book_root = state_root / "paper"

    # Seed existing settled position so state.holdings is non-empty
    _write_plan(
        book_root,
        trade_date="2026-07-30",
        expected="2026-07-31",
        strategy_id="etf_momentum_return",
        action="REBALANCE",
        plan_status="READY",
    )
    settle_forward_plan_v4(
        book_root,
        planned_date="2026-07-30",
        settlement_date="2026-07-31",
        strategy_id="etf_momentum_return",
        execution=pd.DataFrame(),
        holdings=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-07-31"),
                    "security_code": "510300.SH",
                    "shares": 1000.0,
                }
            ]
        ),
        cash=pd.DataFrame([{"trade_date": pd.Timestamp("2026-07-31"), "cash": 500_000.0}]),
        daily_pnl=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-07-31"),
                    "capital_usage": 0.5,
                    "fill_ratio": 1.0,
                    "nav": 1_000_000.0,
                }
            ]
        ),
    )

    def _cash_eval(strategy: Any, request: Any) -> IntentBuildResult:
        snap = build_intent_snapshot(
            empty_intent_frame(),
            strategy_id=request.runtime.strategy_id,
            strategy_version=request.runtime.strategy_version,
            intent_id="cash_exit_1",
            as_of_date=request.context.as_of_date,
            universe_snapshot_id=request.context.data_snapshot_id,
            profile_id=request.runtime.profile_id,
            runtime_spec_hash=request.runtime.runtime_spec_hash,
            cash_target_weight=1.0,
            is_full_snapshot=True,
        )
        return IntentBuildResult(
            intents=empty_intent_frame(),
            observations=pd.DataFrame(),
            status="READY",
            snapshot=snap,
        )

    monkeypatch.setattr(daily_paper, "_evaluate_strategy", _cash_eval)
    monkeypatch.setattr(daily_paper, "_should_rebalance_forward", lambda *a, **kw: True)
    res = daily_paper._run_one(
        config=config,
        allocation=config.strategies[0],
        provider=provider,
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        instruments=provider.instruments,
        frames={"etf_market_daily": prices},
        as_of=pd.Timestamp("2026-08-03"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b",
        registry_hash="r",
    )
    assert res["status"] == "PASS"
    assert res["action"] == "LIQUIDATE_TO_CASH"
    assert res["health"]["plan_status"] == "READY"


def test_strict_boolean_rejects_string_false_in_config_and_eligibility(tmp_path: Path) -> None:
    cfg_path = tmp_path / "bad_bool.yaml"
    cfg_path.write_text(
        """
schema_version: etf_daily_paper/2.0
timezone: Asia/Shanghai
mode: experimental_paper
strategies:
  - strategy_id: etf_momentum_return
    version: v2
    profile_id: analysis_v2_v2
    enabled: "false"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must be a boolean"):
        load_daily_config(cfg_path)

    cfg_path2 = tmp_path / "bad_hard_risk.yaml"
    cfg_path2.write_text(
        """
schema_version: etf_daily_paper/2.0
timezone: Asia/Shanghai
mode: experimental_paper
hard_risk_blocks: "false"
strategies:
  - strategy_id: etf_momentum_return
    version: v2
    profile_id: analysis_v2_v2
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="hard_risk_blocks"):
        load_daily_config(cfg_path2)


def test_mixed_timezone_known_at_localizes_naive_to_shanghai_before_utc() -> None:
    mixed = pd.Series(["2026-08-03 16:00:00", "2026-08-03T16:00:00+08:00", None])
    utc = _to_utc_series(mixed, default_tz="Asia/Shanghai")
    expected = pd.Timestamp("2026-08-03T08:00:00+00:00")
    assert utc.iloc[0] == expected
    assert utc.iloc[1] == expected
    assert pd.isna(utc.iloc[2])


# ---------------------------------------------------------------------------
# 5. Portfolio layer: LIQUIDATE_TO_CASH, ADR-018 BLOCKED_SIGNAL, [F2-6] REJECTED fallback
# ---------------------------------------------------------------------------
def _write_portfolio_policy(
    path: Path, *, max_single: float = 0.5, breach_policy: str = "reject"
) -> Path:
    path.write_text(
        f"""
schema_version: portfolio_policy/1.0
portfolio_id: p_test
allocation_mode: static_weights
breach_policy: {breach_policy}
strategy_weights:
  - strategy_id: s1
    version: v1
    weight: 1.0
risk_limits:
  max_single_instrument_weight: {max_single}
  max_gross_exposure: 1.0
""",
        encoding="utf-8",
    )
    return path


def test_portfolio_layer_liquidate_to_cash_and_rejected_fallback_and_blocked_signal(
    tmp_path: Path,
) -> None:
    source = Path(__file__).parents[2]
    alloc = StrategyAllocation(strategy_id="s1", version="v1", allocation=1.0, profile_id="p")
    config = replace(_base_config(tmp_path, source), strategies=(alloc,))
    state_root = tmp_path / "state"
    p_book = state_root / "portfolio"
    cal = pd.DatetimeIndex(
        [pd.Timestamp("2026-08-03"), pd.Timestamp("2026-08-04"), pd.Timestamp("2026-08-05")]
    )
    prices = _sample_prices()
    instruments = _sample_instruments()

    # Seed portfolio with prior settled holdings on 2026-07-31 targeting 510300.SH @ 0.4
    _write_plan(
        p_book,
        trade_date="2026-07-30",
        expected="2026-07-31",
        strategy_id="p_test",
        action="REBALANCE",
        plan_status="READY",
        intent=pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [0.4]}),
    )
    settle_forward_plan_v4(
        p_book,
        planned_date="2026-07-30",
        settlement_date="2026-07-31",
        strategy_id="p_test",
        execution=pd.DataFrame(),
        holdings=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-07-31"),
                    "security_code": "510300.SH",
                    "shares": 100_000.0,
                }
            ]
        ),
        cash=pd.DataFrame([{"trade_date": pd.Timestamp("2026-07-31"), "cash": 600_000.0}]),
        daily_pnl=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-07-31"),
                    "capital_usage": 0.4,
                    "fill_ratio": 1.0,
                    "nav": 1_000_000.0,
                }
            ]
        ),
    )

    # Case A: [F2-6] REJECTED must persist fallback target_weights (0.4) & cash_weight (0.6), not
    # empty/1.0
    sub_dir_reject = _write_plan(
        state_root / "paper",
        trade_date="2026-08-03",
        expected="2026-08-04",
        strategy_id="s1",
        action="REBALANCE",
        plan_status="READY",
        intent=pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [0.9]}),
    )
    policy_reject = _write_portfolio_policy(
        tmp_path / "policy_reject.yaml", max_single=0.5, breach_policy="reject"
    )
    summary_reject = _run_portfolio_layer(
        config=config,
        policy_path=policy_reject,
        strategy_results=[
            {
                "strategy_id": "s1",
                "version": "v1",
                "status": "PASS",
                "artifact_path": str(sub_dir_reject),
            }
        ],
        instruments=instruments,
        frames={"etf_market_daily": prices},
        as_of=pd.Timestamp("2026-08-03"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b",
        registry_hash="r",
    )
    assert summary_reject["status"] == "REJECTED_RISK_LIMIT"
    assert summary_reject["target_weights"] == {"510300.SH": pytest.approx(0.4)}
    assert summary_reject["cash_weight"] == pytest.approx(0.6)
    pt_json = json.loads(
        (Path(summary_reject["artifact_path"]) / "portfolio_target.json").read_text()
    )
    assert pt_json["target_weights"] == {"510300.SH": pytest.approx(0.4)}
    assert pt_json["cash_weight"] == pytest.approx(0.6)

    # Case B: ADR-018 BLOCKED_SIGNAL sub-strategy must trigger BLOCKED_SUBSTRATEGY
    summary_blocked = _run_portfolio_layer(
        config=config,
        policy_path=policy_reject,
        strategy_results=[
            {
                "strategy_id": "s1",
                "version": "v1",
                "status": "BLOCKED_SIGNAL",
                "artifact_path": str(sub_dir_reject),
            }
        ],
        instruments=instruments,
        frames={"etf_market_daily": prices},
        as_of=pd.Timestamp("2026-08-04"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b",
        registry_hash="r",
    )
    assert summary_blocked["status"] == "BLOCKED_SUBSTRATEGY"
    assert summary_blocked["action"] == "HOLD_LAST_TARGET"

    # Case C: Empty aggregated target with non-empty holdings -> LIQUIDATE_TO_CASH (no crash!)
    state_root_liq = tmp_path / "state_liq"
    p_book_liq = state_root_liq / "portfolio"
    _write_plan(
        p_book_liq,
        trade_date="2026-07-30",
        expected="2026-07-31",
        strategy_id="p_test",
        action="REBALANCE",
        plan_status="READY",
        intent=pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [0.4]}),
    )
    settle_forward_plan_v4(
        p_book_liq,
        planned_date="2026-07-30",
        settlement_date="2026-07-31",
        strategy_id="p_test",
        execution=pd.DataFrame(),
        holdings=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-07-31"),
                    "security_code": "510300.SH",
                    "shares": 100_000.0,
                }
            ]
        ),
        cash=pd.DataFrame([{"trade_date": pd.Timestamp("2026-07-31"), "cash": 600_000.0}]),
        daily_pnl=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-07-31"),
                    "capital_usage": 0.4,
                    "fill_ratio": 1.0,
                    "nav": 1_000_000.0,
                }
            ]
        ),
    )
    sub_dir_liq = _write_plan(
        state_root_liq / "paper",
        trade_date="2026-08-03",
        expected="2026-08-04",
        strategy_id="s1",
        action="LIQUIDATE_TO_CASH",
        plan_status="READY",
        intent=pd.DataFrame(columns=["security_code", "target_weight"]),
        carried=pd.DataFrame(columns=["security_code", "target_weight"]),
    )
    summary_liq = _run_portfolio_layer(
        config=config,
        policy_path=policy_reject,
        strategy_results=[
            {
                "strategy_id": "s1",
                "version": "v1",
                "status": "PASS",
                "artifact_path": str(sub_dir_liq),
            }
        ],
        instruments=instruments,
        frames={"etf_market_daily": prices},
        as_of=pd.Timestamp("2026-08-03"),
        calendar=cal,
        state_root=state_root_liq,
        bundle_hash="b",
        registry_hash="r",
    )
    assert summary_liq["action"] == "LIQUIDATE_TO_CASH"
    assert summary_liq["status"] == "READY"


# ---------------------------------------------------------------------------
# 6. personal_paper cross-day bundle metadata (no sha256 lock) & flock
# ---------------------------------------------------------------------------
def test_personal_paper_cross_day_bundle_allows_new_manifest_sha256_and_checks_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(__file__).parents[2]
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    manifest = bundle / "bundle_manifest.yaml"
    manifest.write_text(
        "bundle_id: fixture\nsource_provider: tencent\nadjustment_policy: raw_and_hfq\n",
        encoding="utf-8",
    )
    elig = tmp_path / "elig.json"
    elig.write_text(
        json.dumps(
            {
                "allowed": True,
                "evidence_class": "automated",
                "strategy_id": "etf_momentum_return",
                "strategy_version": "v2",
                "valid_from": "2026-08-01",
                "valid_until": "2099-12-31",
            }
        ),
        encoding="utf-8",
    )
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "technical_status": "PASS",
                "bundle_manifest_sha256": "stale_previous_day_sha256",
                "bundle_id": "fixture",
                "provider": "tencent",
                "adjustment_policy": "raw_and_hfq",
            }
        ),
        encoding="utf-8",
    )
    release = tmp_path / "release.json"
    release.write_text(json.dumps({"release_sha256": "rel1"}), encoding="utf-8")
    monkeypatch.setattr(
        daily_paper,
        "load_technical_evidence_set",
        lambda _: (
            {"evidence_set_id": "ev1"},
            {"eligibility": elig, "data_policy": policy, "release_manifest": release},
        ),
    )
    monkeypatch.setattr(
        daily_paper,
        "verify_bundle_manifest",
        lambda _: {"status": "PASS", "bundle_id": "fixture", "source_provider": "tencent"},
    )
    config = replace(
        _base_config(tmp_path, source, hard_risk_blocks=False),
        mode="personal_paper",
        evidence_mode="automated",
        release_sha256="rel1",
        technical_evidence_set=tmp_path / "ev_set.json",
        data_bundle_root=bundle,
    )
    # Different bundle_manifest_sha256 with matching metadata must NOT fail!
    res = run_daily_paper(
        config,
        provider=_provider_through("2026-07-31"),
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        target_date="2026-08-01",  # weekend -> quick NO_NEW_SESSION after passing governance checks
    )
    assert res["status"] == "NO_NEW_SESSION"

    # Mismatched adjustment_policy MUST fail
    manifest.write_text(
        "bundle_id: fixture\nsource_provider: tencent\nadjustment_policy: qfq_only\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="adjustment_policy"):
        run_daily_paper(
            config,
            provider=_provider_through("2026-07-31"),
            registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
            target_date="2026-08-01",
        )

    # Strict bool: allowed="false" MUST fail
    elig.write_text(
        json.dumps(
            {
                "allowed": "false",
                "evidence_class": "automated",
                "strategy_id": "etf_momentum_return",
                "strategy_version": "v2",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="eligibility is blocked"):
        run_daily_paper(
            config,
            provider=_provider_through("2026-07-31"),
            registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
            target_date="2026-08-01",
        )


def test_run_daily_paper_enforces_exclusive_flock(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    config = _base_config(tmp_path, source)
    state_root = config.state_dir.resolve()
    state_root.mkdir(parents=True, exist_ok=True)
    lock_path = state_root / ".daily_paper.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="exclusive lock"):
            run_daily_paper(
                config,
                provider=_provider_through("2026-07-31"),
                registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
                target_date="2026-08-01",
            )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ---------------------------------------------------------------------------
# 7. Forward v4: split_ratios before execution, planned_orders_sha256, _CORE_STATE_KEYS, official
# PnL
# ---------------------------------------------------------------------------
def test_forward_v4_split_before_execution_and_planned_orders_hash_and_core_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_session_clock(monkeypatch)
    root = tmp_path / "book"
    sid = "s_split"
    # Day 1: buy 1000 shares @ 4.0
    _write_plan(
        root,
        trade_date="2026-08-03",
        expected="2026-08-04",
        strategy_id=sid,
        evidence_class="official",
    )
    plan1 = json.loads((session_path(root, sid, "2026-08-03") / "plan_manifest.json").read_text())
    assert "planned_orders_sha256" in plan1

    exec1 = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "side": "buy",
                "filled_shares": 1000.0,
                "execution_price": 4.0,
                "execution_status": "FILLED",
            }
        ]
    )
    settle_forward_plan_v4(
        root,
        planned_date="2026-08-03",
        settlement_date="2026-08-04",
        strategy_id=sid,
        execution=exec1,
        holdings=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-08-04"),
                    "security_code": "510300.SH",
                    "shares": 1000.0,
                    "close_price": 4.0,
                }
            ]
        ),
        cash=pd.DataFrame([{"trade_date": pd.Timestamp("2026-08-04"), "cash": 96_000.0}]),
        daily_pnl=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-08-04"),
                    "capital_usage": 0.04,
                    "fill_ratio": 1.0,
                    "nav": 100_000.0,
                }
            ]
        ),
    )
    st1 = rebuild_forward_state(root, sid, 100_000.0)
    assert st1.avg_costs["510300.SH"] == pytest.approx(4.0)

    # Day 2: 2-for-1 split (1000 -> 2000 shares, avg_cost 4.0 -> 2.0) AND buy 2000 more @ 2.2
    # Post-split + buy avg_cost = (2000 * 2.0 + 2000 * 2.2) / 4000 = 2.1!
    _write_plan(
        root,
        trade_date="2026-08-04",
        expected="2026-08-05",
        strategy_id=sid,
        previous=st1.last_settlement_sha256,
        evidence_class="official",
    )
    ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-05"),
                "security_code": "510300.SH",
                "action_type": "split",
                "split_ratio": 2.0,
            }
        ]
    )
    exec2 = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "side": "buy",
                "filled_shares": 2000.0,
                "execution_price": 2.2,
                "execution_status": "FILLED",
            }
        ]
    )
    settle_forward_plan_v4(
        root,
        planned_date="2026-08-04",
        settlement_date="2026-08-05",
        strategy_id=sid,
        execution=exec2,
        holdings=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-08-05"),
                    "security_code": "510300.SH",
                    "shares": 4000.0,
                    "close_price": 2.3,
                }
            ]
        ),
        cash=pd.DataFrame([{"trade_date": pd.Timestamp("2026-08-05"), "cash": 91_600.0}]),
        daily_pnl=pd.DataFrame(
            [
                {
                    "trade_date": pd.Timestamp("2026-08-05"),
                    "capital_usage": 0.09,
                    "fill_ratio": 1.0,
                    "nav": 100_800.0,
                }
            ]
        ),
        corporate_actions=ca,
    )
    st2 = rebuild_forward_state(root, sid, 100_000.0)
    assert st2.avg_costs["510300.SH"] == pytest.approx(2.1)
    assert st2.peak_prices["510300.SH"] == pytest.approx(2.3)

    # load_forward_daily_pnl allows "official" evidence_class
    pnl = load_forward_daily_pnl(root, sid, 100_000.0)
    assert len(pnl) == 2
    assert bool(pnl["valid_forward_session"].all())

    # Tampering peak_nav in state_v3.json triggers CACHE_REBUILT
    cache_path = root / f"strategy_id={sid}" / "state_v3.json"
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    cached["peak_nav"] = 999_999.0
    cache_path.write_text(json.dumps(cached), encoding="utf-8")
    st2_rebuilt = rebuild_forward_state(root, sid, 100_000.0)
    assert st2_rebuilt.cache_status == "CACHE_REBUILT"

    # Tampering planned_orders.parquet raises ForwardStateCorruptionError
    po_path = session_path(root, sid, "2026-08-04") / "planned_orders.parquet"
    pd.DataFrame({"security_code": ["510500.SH"], "target_weight": [0.9]}).to_parquet(
        po_path, index=False
    )
    with pytest.raises(ForwardStateCorruptionError, match="planned_orders hash"):
        rebuild_forward_state(root, sid, 100_000.0)


# ---------------------------------------------------------------------------
# 8. paper_book.py & paper.py hardening
# ---------------------------------------------------------------------------
def test_paper_book_replay_catches_nan_return_nav_step_and_missing_state_json(
    tmp_path: Path,
) -> None:
    root = tmp_path / "book_nan"
    init_paper_book(
        root,
        PaperBookConfig(
            book_id="b1",
            strategy_ids=("s",),
            profile_sha256="p",
            runtime_sha256="r",
            execution_contract={"model": "next_open"},
        ),
    )
    intent = pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [1.0]})
    orders = pd.DataFrame({"security_code": ["510300.SH"], "requested_notional": [100.0]})
    write_t_session(
        root,
        trade_date="2026-01-02",
        strategy_id="s",
        strategy_version="v1",
        intent=intent,
        planned_orders=orders,
        config_sha256="c1",
    )
    # NaN net_return must NOT be silently filled with 0.0
    settle_t1_session(
        root,
        trade_date="2026-01-02",
        strategy_id="s",
        execution=orders.assign(execution_status="FILLED"),
        holdings=pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-03")]}),
        daily_pnl=pd.DataFrame(
            {
                "trade_date": [pd.Timestamp("2026-01-03")],
                "net_return": [float("nan")],
                "nav_open": [1_000_000.0],
                "nav": [1_000_000.0],
            }
        ),
    )
    replay = replay_paper_book(root)
    assert replay["status"] == "BLOCK"
    assert "invalid_net_return" in replay["issues"]

    # Missing state.json with existing sessions must NOT silently reset to 1,000,000
    root_v3 = tmp_path / "book_v3"
    write_forward_plan(
        root_v3,
        trade_date="2026-01-02",
        strategy_id="s",
        strategy_version="v1",
        intent=intent,
        planned_orders=orders,
        config_sha256="c1",
        bundle_sha256="b1",
        registry_sha256="r1",
        release_sha256="rel1",
    )
    settle_forward_plan(
        root_v3,
        planned_date="2026-01-02",
        settlement_date="2026-01-03",
        strategy_id="s",
        execution=orders.assign(execution_status="FILLED"),
        holdings=pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-03")]}),
        cash=pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-03")], "cash": [500_000.0]}),
        daily_pnl=pd.DataFrame(
            {
                "trade_date": [pd.Timestamp("2026-01-03")],
                "net_return": [0.05],
                "nav_open": [1_000_000.0],
                "nav": [1_050_000.0],
            }
        ),
        state={"cash": 500_000.0, "holdings": {}, "nav": 1_050_000.0},
    )
    assert replay_paper_book(root_v3)["status"] == "PASS"
    (root_v3 / "strategy_id=s" / "state.json").unlink()
    with pytest.raises(FileNotFoundError, match="state.json is missing"):
        forward_state(root_v3, "s")


def test_paper_write_session_rejects_nan_and_is_idempotent(tmp_path: Path) -> None:
    intent = pd.DataFrame({"security_code": ["510300.SH"], "target_weight": [1.0]})
    orders = pd.DataFrame({"security_code": ["510300.SH"], "requested_notional": [100.0]})
    s1 = write_paper_session(
        tmp_path,
        trade_date="2026-08-03",
        strategy_id="s1",
        strategy_version="v1",
        intent=intent,
        planned_orders=orders,
        config_sha256="cfg",
    )
    s2 = write_paper_session(
        tmp_path,
        trade_date="2026-08-03",
        strategy_id="s1",
        strategy_version="v1",
        intent=intent,
        planned_orders=orders,
        config_sha256="cfg",
    )
    assert s1 == s2
    with pytest.raises(ValueError):
        write_paper_session(
            tmp_path,
            trade_date="2026-08-04",
            strategy_id="s1",
            strategy_version="v1",
            intent=intent,
            planned_orders=orders,
            config_sha256=float("nan"),  # type: ignore[arg-type]
        )
