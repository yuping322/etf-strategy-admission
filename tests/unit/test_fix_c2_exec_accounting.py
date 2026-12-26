"""
Regression tests for C2 execution simulator, accounting conservation, runner, and portfolio
backtest.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.accounting import TargetWeightAccount, assert_accounting_invariants
from etf_strategy_admission.config import AdmissionConfig, StrategyAllocation
from etf_strategy_admission.data.fixture_provider import FixtureProvider
from etf_strategy_admission.execution import execute_rebalance
from etf_strategy_admission.intent.models import IntentBuildResult, build_intent_snapshot
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.portfolio import (
    PortfolioAllocator,
    PortfolioPolicy,
    PortfolioRiskLimits,
    StrategyWeightSpec,
    run_portfolio_backtest,
)
from etf_strategy_admission.registry import RegisteredStrategy, StrategyRegistry
from etf_strategy_admission.runner import _parse_known_at_utc, evaluate_config

REPO_ROOT = Path(__file__).resolve().parents[2]


def _instruments() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2012-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
                "product_type": "domestic_equity",
                "cross_border": False,
                "underlying_market_id": "CSI300",
                "currency": "CNY",
                "tracking_index_status": "required",
            },
            {
                "security_code": "512880.SH",
                "listing_date": "2016-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "sector_theme",
                "tracking_index_id": "SECURITIES",
                "clone_group_id": "SECURITIES",
                "product_type": "domestic_equity",
                "cross_border": False,
                "underlying_market_id": "SECURITIES",
                "currency": "CNY",
                "tracking_index_status": "required",
            },
            {
                "security_code": "588000.SH",
                "listing_date": "2020-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "STAR50",
                "clone_group_id": "STAR50",
                "product_type": "domestic_equity",
                "cross_border": False,
                "underlying_market_id": "STAR50",
                "currency": "CNY",
                "tracking_index_status": "required",
            },
            {
                "security_code": "513100.SH",
                "listing_date": "2013-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "cross_border",
                "tracking_index_id": "NDX",
                "clone_group_id": "NDX",
                "product_type": "cross_border",
                "cross_border": True,
                "underlying_market_id": "NDX",
                "currency": "CNY",
                "tracking_index_status": "required",
            },
            {
                "security_code": "511010.SH",
                "listing_date": "2013-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "defensive",
                "tracking_index_id": "BOND5Y",
                "clone_group_id": "BOND5Y",
                "product_type": "bond",
                "cross_border": False,
                "underlying_market_id": "BOND5Y",
                "currency": "CNY",
                "tracking_index_status": "required",
            },
        ]
    )


# ---------------------------------------------------------------------------
# 1. execution/simulator.py
# ---------------------------------------------------------------------------
def test_c2_explicit_fees_vs_implicit_slippage_cash_conservation() -> None:
    scenario = ExecutionScenario(
        scenario_id="slip_conservation",
        commission_rate=0.0005,
        exchange_fee_rate=0.0001,
        tax_rate=0.001,
        slippage_bps=15.0,
        impact_bps=5.0,
        participation_rate=1.0,
        min_trade_notional=100.0,
        lot_size=100,
    )
    bars = pd.DataFrame([{"security_code": "510300.SH", "open": 4.0, "close": 4.0, "amount": 1e9}])
    account = TargetWeightAccount(capital_base=1_000_000.0)
    account.on_session_start()
    res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={"510300.SH": 0.5},
        current_holdings=account.holdings,
        cash=float(account.cash or 0.0),
        scenario=scenario,
        nav=1_000_000.0,
        instrument_master=_instruments(),
    )
    row = res.records.iloc[0]
    assert row["explicit_fees"] > 0
    assert row["implicit_slippage"] > 0
    assert np.isclose(
        res.total_fees,
        row["commission"] + row["exchange_fee"] + row["tax"] + row["premium_discount_cost"],
        atol=1e-12,
    )
    assert np.isclose(res.total_fees, row["explicit_fees"], atol=1e-12)
    assert np.isclose(
        row["implicit_slippage"], row["slippage_cost"] + row["impact_cost"], atol=1e-12
    )
    account.apply_execution(res.records, res.cash_after, res.holdings_after)
    account.close_day(
        pd.Timestamp("2026-08-03"),
        {"510300.SH": 4.0},
        {"510300.SH": 0.5},
        res.records,
        res.total_fees,
    )
    assert_accounting_invariants(
        account.daily_pnl(),
        cash_ledger=account.cash_frame(),
        holdings=account.holdings_frame(),
    )


def test_c2_odd_lot_full_exit_exempts_min_notional_and_drift_threshold() -> None:
    scenario = ExecutionScenario(
        scenario_id="odd_exit",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=10_000.0,
        drift_threshold=0.05,
        lot_size=100,
    )
    bars = pd.DataFrame([{"security_code": "510300.SH", "open": 4.0, "close": 4.0, "amount": 1e9}])
    # 50 odd-lot shares worth 200 CNY out of 100,000 NAV (0.2% < 5% drift, 200 < 10,000
    # min_notional)
    res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="i_exit",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={},
        current_holdings={"510300.SH": 50.0},
        cash=99_800.0,
        scenario=scenario,
        nav=100_000.0,
        instrument_master=_instruments(),
    )
    assert res.records.iloc[0]["execution_status"] == "FILLED"
    assert res.holdings_after == {}
    assert res.cash_after > 99_999.0


def test_c2_buy_enforces_cash_buffer_and_pro_rata_allocation() -> None:
    scenario = ExecutionScenario(
        scenario_id="prorata",
        commission_rate=0.0,
        exchange_fee_rate=0.0,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=100.0,
        lot_size=100,
        cash_buffer=0.10,
    )
    bars = pd.DataFrame(
        [
            {"security_code": "510300.SH", "open": 1.0, "close": 1.0, "amount": 1e9},
            {"security_code": "512880.SH", "open": 1.0, "close": 1.0, "amount": 1e9},
        ]
    )
    # NAV = 100,000, cash_buffer = 10% -> must reserve 10,000 cash.
    # Starting cash = 50,000 -> available_buy_cash = 40,000.
    # Hold 50,000 of 511010.SH (not sold because target=0.5? Wait: let's hold 511010.SH at 0.1 and
    # buy two at 0.4 each -> total 0.9 <= 1 - 0.1)
    # Better: cash=50,000, holdings={"511010.SH": 500 @ 100.0 = 50,000}, nav=100,000.
    # Targets: 511010.SH=0.5 (no trade), 510300.SH=0.2, 512880.SH=0.2 -> total target=0.90 <= 0.90.
    # Now shrink cash to 30,000 (nav=80,000 -> reserved=8,000, available=22,000), targets:
    # 511010.SH=0.5 (40k -> held 50k, wait no sell if 511010 is suspended!).
    bars = pd.DataFrame(
        [
            {"security_code": "510300.SH", "open": 1.0, "close": 1.0, "amount": 1e9},
            {"security_code": "512880.SH", "open": 1.0, "close": 1.0, "amount": 1e9},
            {
                "security_code": "511010.SH",
                "open": 100.0,
                "close": 100.0,
                "amount": 1e9,
                "suspended": True,
            },
        ]
    )
    # Held 511010.SH = 60,000 (suspended so cannot sell), cash = 40,000, nav = 100,000.
    # cash_buffer = 0.10 -> reserved = 10,000, available_buy_cash = 30,000.
    # Target: 510300.SH = 0.45 (45,000), 512880.SH = 0.45 (45,000). Total requested = 90,000 >
    # 30,000.
    # Pro-rata: each must get 15,000 (not 30,000 for 510300.SH and 0 for 512880.SH)!
    res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="v1",
        intent_id="i_prorata",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 1.0, "512880.SH": 1.0, "511010.SH": 100.0},
        execution_bars=bars,
        target_weights={"510300.SH": 0.45, "512880.SH": 0.45},
        current_holdings={"511010.SH": 600.0},
        cash=40_000.0,
        scenario=scenario,
        nav=100_000.0,
        instrument_master=_instruments(),
    )
    assert res.cash_after >= 10_000.0 - 1e-9
    assert res.holdings_after["510300.SH"] == 15_000.0
    assert res.holdings_after["512880.SH"] == 15_000.0


def test_c2_direction_aware_price_limits_10_and_20_pct() -> None:
    scenario = ExecutionScenario(
        scenario_id="limits",
        commission_rate=0.0,
        exchange_fee_rate=0.0,
        slippage_bps=0.0,
        participation_rate=1.0,
        min_trade_notional=100.0,
        lot_size=100,
    )
    inst = _instruments()

    # 1) 510300.SH (+10% limit up): buy blocked, sell allowed
    bars_up = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "open": 4.40,
                "close": 4.40,
                "prev_close": 4.00,
                "amount": 1e9,
            }
        ]
    )
    buy_up = execute_rebalance(
        run_id="r",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.40},
        execution_bars=bars_up,
        target_weights={"510300.SH": 0.5},
        current_holdings={},
        cash=100_000.0,
        scenario=scenario,
        nav=100_000.0,
        instrument_master=inst,
    )
    assert buy_up.records.iloc[0]["reject_reason"] == "LIMIT_UP_LOCKED"

    sell_up = execute_rebalance(
        run_id="r",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i2",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 4.40},
        execution_bars=bars_up,
        target_weights={},
        current_holdings={"510300.SH": 1000.0},
        cash=10_000.0,
        scenario=scenario,
        nav=14_400.0,
        instrument_master=inst,
    )
    assert sell_up.records.iloc[0]["execution_status"] == "FILLED"

    # 2) 510300.SH (-10% limit down): sell blocked, buy allowed
    bars_dn = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "open": 3.60,
                "close": 3.60,
                "prev_close": 4.00,
                "amount": 1e9,
            }
        ]
    )
    sell_dn = execute_rebalance(
        run_id="r",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i3",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 3.60},
        execution_bars=bars_dn,
        target_weights={},
        current_holdings={"510300.SH": 1000.0},
        cash=10_000.0,
        scenario=scenario,
        nav=13_600.0,
        instrument_master=inst,
    )
    assert sell_dn.records.iloc[0]["reject_reason"] == "LIMIT_DOWN_LOCKED"

    buy_dn = execute_rebalance(
        run_id="r",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i4",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"510300.SH": 3.60},
        execution_bars=bars_dn,
        target_weights={"510300.SH": 0.5},
        current_holdings={},
        cash=100_000.0,
        scenario=scenario,
        nav=100_000.0,
        instrument_master=inst,
    )
    assert buy_dn.records.iloc[0]["execution_status"] == "FILLED"

    # 3) 588000.SH (STAR ±20%): +12% buy allowed, +20% buy blocked
    bars_star_12 = pd.DataFrame(
        [
            {
                "security_code": "588000.SH",
                "open": 1.12,
                "close": 1.12,
                "prev_close": 1.00,
                "amount": 1e9,
            }
        ]
    )
    buy_star_12 = execute_rebalance(
        run_id="r",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i5",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"588000.SH": 1.12},
        execution_bars=bars_star_12,
        target_weights={"588000.SH": 0.5},
        current_holdings={},
        cash=100_000.0,
        scenario=scenario,
        nav=100_000.0,
        instrument_master=inst,
    )
    assert buy_star_12.records.iloc[0]["execution_status"] == "FILLED"

    bars_star_20 = pd.DataFrame(
        [
            {
                "security_code": "588000.SH",
                "open": 1.20,
                "close": 1.20,
                "prev_close": 1.00,
                "amount": 1e9,
            }
        ]
    )
    buy_star_20 = execute_rebalance(
        run_id="r",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i6",
        trade_date=pd.Timestamp("2026-08-03"),
        current_prices={"588000.SH": 1.20},
        execution_bars=bars_star_20,
        target_weights={"588000.SH": 0.5},
        current_holdings={},
        cash=100_000.0,
        scenario=scenario,
        nav=100_000.0,
        instrument_master=inst,
    )
    assert buy_star_20.records.iloc[0]["reject_reason"] == "LIMIT_UP_LOCKED"


def test_c2_execution_scenario_parameter_validation() -> None:
    inst = _instruments()
    bars = pd.DataFrame([{"security_code": "510300.SH", "open": 4.0, "close": 4.0, "amount": 1e9}])
    bad_kwargs: list[dict[str, object]] = [
        {"scenario_id": "neg_comm", "commission_rate": -0.001},
        {"scenario_id": "neg_slip", "slippage_bps": -1.0},
        {"scenario_id": "over_buf", "cash_buffer": 1.2},
        {"scenario_id": "nan_tax", "tax_rate": float("nan")},
    ]
    for kw in bad_kwargs:
        with pytest.raises(ValueError):
            ExecutionScenario(**kw)  # type: ignore[arg-type]
        sc = ExecutionScenario(scenario_id=str(kw["scenario_id"]))
        for k, v in kw.items():
            if k != "scenario_id":
                object.__setattr__(sc, k, v)
        with pytest.raises(ValueError, match="out of bounds"):
            execute_rebalance(
                run_id="r",
                strategy_id="s",
                strategy_version="v1",
                intent_id="i",
                trade_date=pd.Timestamp("2026-08-03"),
                current_prices={"510300.SH": 4.0},
                execution_bars=bars,
                target_weights={"510300.SH": 0.5},
                current_holdings={},
                cash=100_000.0,
                scenario=sc,
                nav=100_000.0,
                instrument_master=inst,
            )


# ---------------------------------------------------------------------------
# 2. accounting/target_weight.py
# ---------------------------------------------------------------------------
def test_c2_same_day_dividend_before_split_and_last_price_adjusted() -> None:
    account = TargetWeightAccount(
        capital_base=10_000.0,
        cash=2_000.0,
        holdings={"510300.SH": 1_000.0},
        last_prices={"510300.SH": 8.0},
    )
    account.on_session_start()
    # Deliberately put split BEFORE cash_dividend on the same ex_date
    ca = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "ex_date": "2026-08-05",
                "action_type": "split",
                "split_ratio": 2.0,
                "cash_per_share": 0.0,
            },
            {
                "security_code": "510300.SH",
                "ex_date": "2026-08-05",
                "action_type": "cash_dividend",
                "split_ratio": 1.0,
                "cash_per_share": 0.4,
            },
        ]
    )
    divs = account.apply_corporate_actions(pd.Timestamp("2026-08-05"), ca)
    # Must apply dividend on pre-split 1,000 shares (= 400), NOT post-split 2,000 shares (= 800)!
    assert np.isclose(divs, 400.0)
    assert np.isclose(float(account.cash or 0.0), 2_400.0)
    assert np.isclose(account.holdings["510300.SH"], 2_000.0)
    # last_prices adjusted for dividend (8.0 - 0.4 = 7.6), then split (7.6 / 2.0 = 3.8)
    assert np.isclose(account.last_prices["510300.SH"], 3.8)


def test_c2_apply_delistings_clears_zombie_positions() -> None:
    inst = _instruments().copy()
    inst.loc[inst["security_code"].eq("512880.SH"), "delisting_date"] = "2026-08-05"
    account = TargetWeightAccount(
        capital_base=100_000.0,
        cash=50_000.0,
        holdings={"512880.SH": 10_000.0},
        last_prices={"512880.SH": 5.0},
    )
    account.on_session_start()
    proceeds = account.apply_delistings(pd.Timestamp("2026-08-05"), inst)
    assert np.isclose(proceeds, 50_000.0)
    assert "512880.SH" not in account.holdings
    assert np.isclose(float(account.cash or 0.0), 100_000.0)
    account.close_day(pd.Timestamp("2026-08-05"), {}, {}, pd.DataFrame(), 0.0)
    assert_accounting_invariants(
        account.daily_pnl(),
        cash_ledger=account.cash_frame(),
        holdings=account.holdings_frame(),
    )


def test_c2_short_selling_and_negative_cash_guards_and_1e9_invariants() -> None:
    with pytest.raises(ValueError, match="negative or non-finite cash"):
        TargetWeightAccount(capital_base=1000.0, cash=-5.0)
    with pytest.raises(ValueError, match="short position"):
        TargetWeightAccount(capital_base=1000.0, cash=1000.0, holdings={"510300.SH": -10.0})

    acc = TargetWeightAccount(capital_base=1000.0)
    with pytest.raises(ValueError, match="negative or non-finite cash_after"):
        acc.apply_execution(pd.DataFrame(), -1.0, {})
    with pytest.raises(ValueError, match="short position"):
        acc.apply_execution(pd.DataFrame(), 1000.0, {"510300.SH": -1.0})

    # Tampering cash_after breaks 1e-9 cash conservation invariant
    acc.on_session_start()
    acc.close_day(pd.Timestamp("2026-08-03"), {}, {}, pd.DataFrame(), 0.0)
    daily = acc.daily_pnl()
    assert_accounting_invariants(daily)
    tampered = daily.copy()
    tampered.loc[0, "cash_after"] = float(tampered.loc[0, "cash_after"]) + 1e-6
    with pytest.raises(ValueError, match="cash conservation invariant violated"):
        assert_accounting_invariants(tampered)


# ---------------------------------------------------------------------------
# 3. runner.py
# ---------------------------------------------------------------------------


def _intent_row(
    ctx, strategy_id: str, code: str, weight: float, reason: str = "buy"
) -> dict[str, object]:
    return {
        "run_id": ctx.run_id,
        "schema_version": "target_portfolio_intent/1.0",
        "strategy_id": strategy_id,
        "strategy_version": "v1",
        "intent_id": f"{strategy_id}_{ctx.as_of_date.isoformat()}",
        "as_of_date": ctx.as_of_date,
        "signal_instance": f"{strategy_id}_sig",
        "known_at": ctx.known_cutoff,
        "decision_at": ctx.decision_at,
        "effective_from": ctx.effective_from,
        "security_code": code,
        "asset_type": "etf",
        "sleeve": "broad_style",
        "tracking_index_id": "CSI300",
        "clone_group_id": "CSI300",
        "score_raw": 1.0,
        "score": 1.0,
        "rank_pct": 1.0,
        "target_weight": weight,
        "rebalance_reason": reason,
        "gate_id": "none",
        "gate_version": "v1",
        "gate_state": "open",
        "exposure_multiplier": 1.0,
        "source_quality": "ok",
        "source_artifact": "test",
        "source_fingerprint": "fp",
    }


def _make_card_yaml(
    tmp_path: Path,
    strategy_id: str,
    family: str = "rotation",
    role: str = "Core",
    rebalance_type: str = "daily",
) -> Path:
    card_path = tmp_path / f"{strategy_id}.yaml"
    card_path.write_text(
        f"""schema_version: etf_strategy_card/1.0
strategy_id: {strategy_id}
version: v1
display_name: {strategy_id}
status: candidate
family: {family}
hypothesis:
  economic_rationale: test rationale
  failure_modes: [test]
universe:
  asset_type: etf
  sleeves: [broad_style]
signal_definition:
  rebalance:
    type: {rebalance_type}
execution:
  primary_model: next_open
  alternatives: [next_close]
data:
  required_datasets: [etf_market_daily]
evidence:
  source_evidence_id: test_ev
  equivalence_status: pending
risk_budget:
  max_total_exposure: 1.0
  max_single_etf_weight: 1.0
admission:
  requested_role: {role}
ownership:
  owner: test
expected_defects: [test_defect]
""",
        encoding="utf-8",
    )
    return card_path


def test_c2_parse_known_at_utc_mixed_tz_localizes_naive_shanghai() -> None:
    series = pd.Series(
        [
            "2026-08-03 16:00:00",
            "2026-08-03T16:00:00+08:00",
            "2026-08-03T08:00:00Z",
        ]
    )
    parsed = _parse_known_at_utc(series)
    expected = pd.Timestamp("2026-08-03T08:00:00Z")
    assert all(ts == expected for ts in parsed)


def test_c2_rules_v2_rejection_holds_positions_and_accumulates_rejections(tmp_path: Path) -> None:
    inst = _instruments()
    dates = pd.bdate_range("2026-08-03", periods=6)
    price_rows = []
    for dt in dates:
        price_rows.append(
            {
                "trade_date": dt.strftime("%Y-%m-%d"),  # string dates to verify normalization too
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 1e8,
            }
        )
    provider = FixtureProvider(inst, pd.DataFrame(price_rows))
    card_path = _make_card_yaml(tmp_path, "c2_reject_hold")

    def strat(request):
        ctx = request.context
        if ctx.as_of_date == dates[0].date():
            # Valid buy of 510300.SH at 80%
            intents = pd.DataFrame([_intent_row(ctx, "c2_reject_hold", "510300.SH", 0.8, "buy")])
        else:
            # Emit INVALID intent (unknown ETF) on subsequent days -> Rules v2 must reject & HOLD!
            intents = pd.DataFrame([_intent_row(ctx, "c2_reject_hold", "999999.SH", 0.8, "bad")])
        snap = build_intent_snapshot(
            intents,
            strategy_id="c2_reject_hold",
            strategy_version="v1",
            intent_id=str(intents["intent_id"].iloc[0]),
            as_of_date=ctx.as_of_date,
            universe_snapshot_id=ctx.data_snapshot_id,
            profile_id="default",
            runtime_spec_hash=request.runtime.runtime_spec_hash,
        )
        return IntentBuildResult(intents=intents, observations=intents, snapshot=snap)

    reg = StrategyRegistry()
    reg.register(
        RegisteredStrategy(
            strategy_id="c2_reject_hold",
            version="v1",
            card_path=card_path,
            strategy=strat,
        )
    )
    cfg = AdmissionConfig(
        schema_version="admission_run_config/1.0",
        run_id="c2_v2_hold_run",
        mode="research",
        as_of="2026-08-10",
        strict=True,
        fail_closed=True,
        start="2026-08-03",
        end="2026-08-10",
        output_root=tmp_path / "runs",
        benchmark_id="cash",
        primary_scenario="primary",
        decision_rule_set="etf_decision_rules/2.0",
        allocations=(StrategyAllocation("c2_reject_hold", "v1", 1.0, "default"),),
        scenarios=(
            ExecutionScenario(
                scenario_id="primary",
                scenario_role="primary",
                execution_model="next_open",
                min_trade_notional=100.0,
                participation_rate=1.0,
            ),
            ExecutionScenario(
                scenario_id="stress",
                scenario_role="stress",
                execution_model="next_open",
                min_trade_notional=100.0,
                participation_rate=1.0,
            ),
        ),
    )
    final_dir = evaluate_config(cfg, project_root=REPO_ROOT, provider=provider, registry=reg)
    # 1) Holdings must remain invested on all days (NOT liquidated on rejected days)
    daily = pd.read_parquet(
        final_dir / "strategies" / "c2_reject_hold" / "daily_portfolio_pnl.parquet"
    )
    assert (daily["capital_usage"] > 0.75).all()
    # 2) All 4 rejection days must be accumulated in intent_rejections.parquet
    rej = pd.read_parquet(
        final_dir
        / "strategies"
        / "c2_reject_hold"
        / "scenarios"
        / "primary"
        / "intent_rejections.parquet"
    )
    assert len(rej) == 4
    # 3) Manifest was finalized with artifact hashes before publish
    manifest = json.loads((final_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "artifacts" in manifest and len(manifest["artifacts"]) > 0


def test_c2_runner_relative_value_raw_mode_scheduled_only_view_and_staging_cleanup(
    tmp_path: Path,
) -> None:
    inst = _instruments()
    dates = pd.bdate_range("2026-06-01", periods=30)
    price_rows = [
        {"trade_date": dt, "security_code": "510300.SH", "open": 4.0, "close": 4.0, "amount": 1e8}
        for dt in dates
    ]
    provider = FixtureProvider(inst, pd.DataFrame(price_rows))
    # Monthly rebalance + arbitrage family (classify_card().profile_id == "relative_value")
    card_path = _make_card_yaml(
        tmp_path,
        "c2_rv_monthly",
        family="arbitrage",
        role="Diversifier",
        rebalance_type="monthly",
    )

    observed_price_modes: list[str] = []

    def rv_strat(request):
        observed_price_modes.append(request.data.price_mode)
        return IntentBuildResult(
            intents=pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
        )

    reg = StrategyRegistry()
    reg.register(
        RegisteredStrategy(
            strategy_id="c2_rv_monthly",
            version="v1",
            card_path=card_path,
            strategy=rv_strat,
        )
    )
    cfg = AdmissionConfig(
        schema_version="admission_run_config/1.0",
        run_id="c2_rv_run",
        mode="research",
        as_of="2026-07-15",
        strict=True,
        fail_closed=True,
        decision_rule_set="etf_decision_rules/1.0",
        start="2026-06-01",
        end="2026-07-15",
        output_root=tmp_path / "runs",
        benchmark_id="cash",
        primary_scenario="primary",
        allocations=(StrategyAllocation("c2_rv_monthly", "v1", 1.0, "default"),),
        scenarios=(
            ExecutionScenario(
                scenario_id="primary", scenario_role="primary", execution_model="next_open"
            ),
        ),
    )

    view_init_count = {"n": 0}
    from etf_strategy_admission.data.views import StrategyDataView as RealView

    class CountingView(RealView):
        def __init__(self, *args, **kwargs):
            view_init_count["n"] += 1
            super().__init__(*args, **kwargs)

    with patch("etf_strategy_admission.runner.StrategyDataView", CountingView):
        evaluate_config(cfg, project_root=REPO_ROOT, provider=provider, registry=reg)

    # Monthly over June+July = only 2 scheduled days -> StrategyDataView constructed only twice!
    assert view_init_count["n"] == 2
    # classify_card().profile_id == "relative_value" -> auto raw price mode!
    assert observed_price_modes == ["raw", "raw"]

    # Verify .staging is cleaned up when an exception occurs
    def failing_strat(request):
        raise RuntimeError("boom")

    fail_reg = StrategyRegistry()
    fail_reg.register(
        RegisteredStrategy(
            strategy_id="c2_rv_monthly",
            version="v1",
            card_path=card_path,
            strategy=failing_strat,
        )
    )
    fail_cfg = replace(cfg, run_id="c2_fail_cleanup")
    with pytest.raises(RuntimeError, match="boom"):
        evaluate_config(fail_cfg, project_root=REPO_ROOT, provider=provider, registry=fail_reg)
    assert not (tmp_path / "runs" / ".staging" / "c2_fail_cleanup").exists()


# ---------------------------------------------------------------------------
# 4. portfolio/aggregator.py & portfolio/backtest.py
# ---------------------------------------------------------------------------
def test_c2_aggregator_sleeve_equity_cross_border_caps_and_sub_weight_sum() -> None:
    inst = _instruments()
    pol = PortfolioPolicy(
        schema_version="portfolio_policy/1.0",
        portfolio_id="c2_caps",
        allocation_mode="static_weight",
        strategy_weights=(StrategyWeightSpec("s1", "v1", 1.0),),
        risk_limits=PortfolioRiskLimits(
            max_sleeve_weight=0.30,
            max_equity_weight=0.50,
            max_cross_border_weight=0.20,
        ),
    )
    alloc = PortfolioAllocator(pol)

    # Sub-strategy single-strategy weight sum > 1.0 must raise
    with pytest.raises(ValueError, match="target weight sum exceeds 1.0"):
        alloc.aggregate(
            {("s1", "v1"): {"510300.SH": 0.6, "512880.SH": 0.5}}, instrument_master=inst
        )

    # Sleeve, equity, and cross-border caps all trigger and record breaches
    res = alloc.aggregate(
        {
            ("s1", "v1"): {
                "510300.SH": 0.40,  # broad_style + equity -> sleeve capped at 0.30
                "512880.SH": 0.30,  # sector_theme + equity -> equity total 0.60 -> capped at 0.50
                # cross_border -> sleeve capped at 0.30, cross_border capped at 0.20
                "513100.SH": 0.30,
            }
        },
        instrument_master=inst,
    )
    rule_ids = {b.rule_id for b in res.breaches}
    assert "MAX_SLEEVE_WEIGHT" in rule_ids
    assert "MAX_EQUITY_WEIGHT" in rule_ids
    assert "MAX_CROSS_BORDER_WEIGHT" in rule_ids
    assert res.target_weights["510300.SH"] + res.target_weights["512880.SH"] <= 0.50 + 1e-9
    assert res.target_weights["513100.SH"] <= 0.20 + 1e-9


def test_c2_portfolio_backtest_path_traversal_and_price_validation(tmp_path: Path) -> None:
    inst = _instruments()
    policy_path = tmp_path / "pf.yaml"
    policy_path.write_text(
        """schema_version: portfolio_policy/1.0
portfolio_id: c2_pf
allocation_mode: static_weight
strategy_weights:
  - {strategy_id: s1, version: v1, weight: 1.0}
risk_limits:
  max_gross_exposure: 1.0
""",
        encoding="utf-8",
    )
    good_prices = pd.DataFrame(
        [
            {
                "trade_date": "2026-08-03",
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 1e8,
            }
        ]
    )
    reg = StrategyRegistry()

    # Path traversal run_id rejected via is_relative_to
    with pytest.raises(ValueError, match="escapes output_root"):
        run_portfolio_backtest(
            policy_path=policy_path,
            provider=FixtureProvider(inst, good_prices),
            registry=reg,
            output_root=tmp_path / "out",
            run_id="../escape",
        )

    # Invalid negative price panel rejected via validate_price_panel
    bad_prices = pd.DataFrame(
        [
            {
                "trade_date": "2026-08-03",
                "security_code": "510300.SH",
                "open": -1.0,
                "close": 4.0,
                "amount": 1e8,
            }
        ]
    )
    with pytest.raises(ValueError, match="invalid open"):
        run_portfolio_backtest(
            policy_path=policy_path,
            provider=FixtureProvider(inst, bad_prices),
            registry=reg,
            output_root=tmp_path / "out",
            run_id="bad_price_run",
        )


def test_c2_runner_next_open_uses_t_plus_1_open_valuation(tmp_path: Path) -> None:
    inst = _instruments()
    # Day 0: close=4.0; Day 1: open=5.0 (+25% gap), close=5.0; Day 2: open=5.0, close=5.0
    price_rows = [
        {
            "trade_date": "2026-08-03",
            "security_code": "510300.SH",
            "open": 4.0,
            "close": 4.0,
            "amount": 1e9,
        },
        {
            "trade_date": "2026-08-04",
            "security_code": "510300.SH",
            "open": 4.0,
            "close": 4.0,
            "amount": 1e9,
        },
        {
            "trade_date": "2026-08-05",
            "security_code": "510300.SH",
            "open": 5.0,
            "close": 5.0,
            "amount": 1e9,
        },
    ]
    provider = FixtureProvider(inst, pd.DataFrame(price_rows))
    card_path = _make_card_yaml(tmp_path, "c2_next_open")

    def hold_half(request):
        ctx = request.context
        intents = pd.DataFrame([_intent_row(ctx, "c2_next_open", "510300.SH", 0.5, "hold")])
        snap = build_intent_snapshot(
            intents,
            strategy_id="c2_next_open",
            strategy_version="v1",
            intent_id=str(intents["intent_id"].iloc[0]),
            as_of_date=ctx.as_of_date,
            universe_snapshot_id=ctx.data_snapshot_id,
            profile_id="default",
            runtime_spec_hash=request.runtime.runtime_spec_hash,
        )
        return IntentBuildResult(intents=intents, observations=intents, snapshot=snap)

    reg = StrategyRegistry()
    reg.register(
        RegisteredStrategy(
            strategy_id="c2_next_open",
            version="v1",
            card_path=card_path,
            strategy=hold_half,
        )
    )
    cfg = AdmissionConfig(
        schema_version="admission_run_config/1.0",
        run_id="c2_next_open_val",
        mode="research",
        as_of="2026-08-05",
        strict=True,
        fail_closed=True,
        decision_rule_set="etf_decision_rules/1.0",
        start="2026-08-03",
        end="2026-08-05",
        output_root=tmp_path / "runs",
        benchmark_id="cash",
        primary_scenario="primary",
        allocations=(StrategyAllocation("c2_next_open", "v1", 1.0, "default"),),
        scenarios=(
            ExecutionScenario(
                scenario_id="primary",
                scenario_role="primary",
                execution_model="next_open",
                commission_rate=0.0,
                exchange_fee_rate=0.0,
                slippage_bps=0.0,
                min_trade_notional=100.0,
                participation_rate=1.0,
            ),
        ),
    )
    final_dir = evaluate_config(cfg, project_root=REPO_ROOT, provider=provider, registry=reg)
    orders = pd.read_parquet(
        final_dir / "strategies" / "c2_next_open" / "scenarios" / "primary" / "order_ledger.parquet"
    )
    # On 2026-08-04, bought 500k / 4.0 = 125,000 shares (cash=500k).
    # On 2026-08-05, open jumps to 5.0 -> holding value = 625k, NAV_open = 1,125k, target 50% =
    # 562.5k -> must SELL 62.5k!
    day2 = orders[pd.to_datetime(orders["trade_date"]) == pd.Timestamp("2026-08-05")]
    assert not day2.empty
    assert day2.iloc[0]["side"] == "sell"
    assert np.isclose(float(day2.iloc[0]["requested_notional"]), 62_500.0, atol=1.0)
