"""Regression tests for Batch 32 hardening fixes, runner NO_REBALANCE, and forward state replay."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.accounting import TargetWeightAccount, assert_accounting_invariants
from etf_strategy_admission.config import AdmissionConfig, StrategyAllocation
from etf_strategy_admission.daily_paper import DailyPaperConfig, run_daily_paper
from etf_strategy_admission.daily_report import render_daily_report
from etf_strategy_admission.data.bundle import verify_bundle_manifest, write_bundle_manifest
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.execution import execute_rebalance
from etf_strategy_admission.forward import (
    rebuild_forward_state,
    settle_forward_plan_v4,
    write_forward_plan_v4,
)
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.portfolio import run_portfolio_backtest
from etf_strategy_admission.registry import (
    RegisteredStrategy,
    StrategyRegistry,
    discover_installed_strategy_registry,
)
from etf_strategy_admission.runner import evaluate_config
from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)
from tests.strategy_lab_support import strategy_bundle_dir

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_update_tencent_cli_supports_catalog_alias_and_backfill_start() -> None:
    env = os.environ.copy()
    src_path = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = (
        f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    )
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "update_tencent_etf_bundle.py"), "--help"],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    assert "--catalog" in proc.stdout
    assert "--backfill-start" in proc.stdout


def test_dividend_cash_before_execution_no_double_count_with_execution() -> None:
    """Cash dividend + same-day execution must not double-count cash_before_execution."""
    account = TargetWeightAccount(
        capital_base=100_000.0,
        cash=50_000.0,
        holdings={"510300.SH": 10_000.0},
        previous_nav=100_000.0,
    )
    account.on_session_start()
    ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "action_type": "cash_dividend",
                "cash_per_share": 0.10,
                "split_ratio": 1.0,
            }
        ]
    )
    div = account.apply_corporate_actions(pd.Timestamp("2026-08-04"), ca)
    assert div == pytest.approx(1000.0)
    assert account.cash == pytest.approx(51_000.0)

    # Buy another 1000 shares at 4.90 (4900 notional + 5 fee)
    exec_df = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "side": "buy",
                "filled_shares": 1000.0,
                "execution_price": 4.90,
                "filled_notional": 4900.0,
                "commission": 3.0,
                "exchange_fee": 2.0,
                "tax": 0.0,
                "slippage_cost": 0.0,
                "impact_cost": 0.0,
                "premium_discount_cost": 0.0,
                "total_fee": 5.0,
                "execution_status": "FILLED",
                "requested_notional": 4900.0,
            }
        ]
    )
    account.apply_execution(exec_df, 51_000.0 - 4905.0, {"510300.SH": 11_000.0})
    account.close_day(
        pd.Timestamp("2026-08-04"),
        {"510300.SH": 4.90},
        {"510300.SH": 0.54},
        exec_df,
        5.0,
    )
    # session_start_cash was 50_000; cash_before_execution = 50_000 + 1_000 dividend = 51_000
    cash_row = account.cash_frame().iloc[-1]
    assert cash_row["cash_before_execution"] == pytest.approx(51_000.0)
    assert cash_row["cash"] == pytest.approx(46_095.0)
    assert cash_row["cash_change"] == pytest.approx(46_095.0 - 50_000.0)
    assert_accounting_invariants(account.daily_pnl())


def test_simulator_odd_lot_full_liquidation_after_split() -> None:
    """Full liquidation sells odd-lot shares > lot_size (e.g. 150 after a 1.5x split)."""
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
                "settlement_cycle": "T+1",
            }
        ]
    )
    bars = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 1e9,
            }
        ]
    )
    scenario = ExecutionScenario(
        scenario_id="s1",
        execution_model="next_open",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        tax_rate=0.0,
        slippage_bps=1.0,
        participation_rate=0.02,
        min_trade_notional=100.0,
        lot_size=100,
        drift_threshold=0.0,
    )
    res = execute_rebalance(
        run_id="r1",
        strategy_id="s",
        strategy_version="v1",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-04"),
        current_prices={"510300.SH": 4.0},
        execution_bars=bars,
        target_weights={},
        current_holdings={"510300.SH": 150.0},
        cash=10_000.0,
        scenario=scenario,
        nav=10_600.0,
        instrument_master=instruments,
    )
    assert res.holdings_after == {}
    assert float(res.records.iloc[0]["filled_shares"]) == pytest.approx(150.0)


def test_qfq_legacy_and_qfq_adjustment_policy_block_corporate_actions(tmp_path: Path) -> None:
    pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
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

    # Legacy manifest with qfq adjustment_policy and omitted price_basis must still block
    write_bundle_manifest(tmp_path, adjustment_policy="tencent_qfq")
    receipt = verify_bundle_manifest(tmp_path)
    assert receipt["status"] == "BLOCK"
    assert "qfq_legacy_conflicts_with_corporate_actions" in receipt["issues"]

    # ParquetETFProvider without manifest (defaults to qfq_legacy) also blocks corporate_actions
    (tmp_path / "bundle_manifest.yaml").unlink()
    provider = ParquetETFProvider(tmp_path)
    with pytest.raises(ValueError, match="qfq_legacy_conflicts_with_corporate_actions"):
        provider.dataset("corporate_actions", "2026-08-01", "2026-08-10")


def test_strategy_data_view_rejects_inf_adj_factor() -> None:
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
            }
        ]
    )
    prices = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.1,
                "amount": 1e8,
                "adj_factor": float("inf"),
            }
        ]
    )
    view = StrategyDataView(
        prices,
        instruments,
        pd.Timestamp("2026-08-03"),
        pd.Timestamp("2026-08-03 16:00:00+08:00"),
    )
    with pytest.raises(ValueError, match="adj_factor"):
        view.prices(price_mode="hfq")
    # raw mode ignores adj_factor
    raw = view.prices(price_mode="raw")
    assert float(raw["close"].iloc[0]) == pytest.approx(4.1)


def _make_synthetic_bundle(
    root: Path,
    *,
    codes: list[str],
    dates: pd.DatetimeIndex,
    price_map: dict[str, list[float]] | None = None,
    adj_map: dict[str, list[float]] | None = None,
    nav_map: dict[str, list[float]] | None = None,
    index_map: dict[str, list[float]] | None = None,
    price_basis: str = "raw_with_adj_factor",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    inst_rows = []
    for idx, code in enumerate(codes):
        inst_rows.append(
            {
                "security_code": code,
                "listing_date": "2015-01-01",
                "delisting_date": pd.NaT,
                "asset_type": "etf",
                "sleeve": "defensive" if code.startswith("511") else "broad_style",
                "tracking_index_id": f"IDX_{idx}",
                "clone_group_id": f"CG_{code}",
                "settlement_cycle": "T+0" if code.startswith(("511", "518", "513")) else "T+1",
                "cross_border": code.startswith("513"),
                "cash_equivalent": code == "511880.SH",
                "product_type": (
                    "money"
                    if code == "511880.SH"
                    else ("bond" if code.startswith("511") else "domestic_equity")
                ),
            }
        )
    pd.DataFrame(inst_rows).to_parquet(root / "instrument_master.parquet", index=False)

    mkt_rows = []
    for c_idx, code in enumerate(codes):
        closes = (
            price_map[code]
            if price_map and code in price_map
            else [10.0 * (1.0 + 0.001 * (i + c_idx)) for i in range(len(dates))]
        )
        adjs = adj_map[code] if adj_map and code in adj_map else [1.0] * len(dates)
        for i, dt in enumerate(dates):
            row = {
                "trade_date": dt,
                "security_code": code,
                "open": float(closes[i]),
                "close": float(closes[i]),
                "amount": 5e8,
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00"),
            }
            if price_basis == "raw_with_adj_factor":
                row["adj_factor"] = float(adjs[i])
            mkt_rows.append(row)
    pd.DataFrame(mkt_rows).to_parquet(root / "etf_market_daily.parquet", index=False)

    if nav_map is not None:
        nav_rows = [
            {
                "trade_date": dt,
                "security_code": code,
                "nav": float(nav_map[code][i]),
                "iopv": float("nan"),
                "nav_source": "test",
            }
            for code in codes
            if code in nav_map
            for i, dt in enumerate(dates)
        ]
        pd.DataFrame(nav_rows).to_parquet(root / "nav_iopv.parquet", index=False)

    if index_map is not None:
        idx_rows = [
            {
                "trade_date": dt,
                "security_code": idx_code,
                "high": float(vals[i]) * 1.005,
                "low": float(vals[i]) * 0.995,
                "close": float(vals[i]),
            }
            for idx_code, vals in index_map.items()
            for i, dt in enumerate(dates)
        ]
        pd.DataFrame(idx_rows).to_parquet(root / "index_market_daily.parquet", index=False)

    write_bundle_manifest(root, price_basis=price_basis)
    return root


@pytest.mark.requires_strategy_lab
def test_runner_skips_execute_rebalance_on_no_rebalance(tmp_path: Path) -> None:
    """Runner preserves drifting holdings with zero orders/fees on NO_REBALANCE sessions."""
    dates = pd.bdate_range("2026-07-01", periods=10)
    # Asset A rises strongly, Asset B stays flat -> weights drift every day
    bundle = _make_synthetic_bundle(
        tmp_path / "bundle",
        codes=["510300.SH", "511010.SH"],
        dates=dates,
        price_map={
            "510300.SH": [10.0 * (1.03**i) for i in range(len(dates))],
            "511010.SH": [100.0 for _ in range(len(dates))],
        },
    )
    provider = ParquetETFProvider(bundle, require_manifest=True)

    call_count = {"n": 0}

    def drift_band_strategy(request: StrategyRequest) -> IntentBuildResult:
        call_count["n"] += 1
        if call_count["n"] == 1:
            uni = request.data.universe().copy()
            uni["target_weight"] = 0.5
            uni["score_raw"] = 1.0
            return make_target_portfolio(request, uni, observations=uni)
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("HOLD_DRIFT",),
        )

    registry = StrategyRegistry()
    bundle_root = strategy_bundle_dir("etf_fixed_income_plus")
    registry.register(
        RegisteredStrategy(
            strategy_id="etf_fixed_income_plus",
            version="v1",
            card_path=bundle_root / "strategy.yaml",
            strategy=drift_band_strategy,
            bundle_root=bundle_root,
            profile_paths={"fixture_v1": bundle_root / "profiles" / "fixture_v1.yaml"},
            strategy_entrypoint="test:drift_band_strategy",
        )
    )
    cfg = AdmissionConfig(
        schema_version="admission_run_config/1.0",
        run_id="test_no_rebalance_skip",
        mode="research",
        as_of=dates[-1].date().isoformat(),
        start=dates[0].date().isoformat(),
        end=dates[-1].date().isoformat(),
        strict=False,
        decision_rule_set="etf_decision_rules/1.0",
        fail_closed=False,
        allocations=(
            StrategyAllocation(
                strategy_id="etf_fixed_income_plus",
                version="v1",
                allocation=1.0,
                profile_id="fixture_v1",
            ),
        ),
        scenarios=(
            ExecutionScenario(
                scenario_id="std",
                execution_model="next_open",
                commission_rate=0.0003,
                exchange_fee_rate=0.0001,
                tax_rate=0.0,
                slippage_bps=1.0,
                participation_rate=0.05,
                min_trade_notional=100.0,
                lot_size=100,
                drift_threshold=0.0,
            ),
        ),
        primary_scenario="std",
        output_root=tmp_path / "runs",
        benchmark_id="cash",
    )
    run_dir = evaluate_config(cfg, project_root=REPO_ROOT, provider=provider, registry=registry)
    exec_df = pd.read_parquet(
        run_dir / "strategies" / "etf_fixed_income_plus" / "order_ledger.parquet"
    )
    # Only the initial rebalance day (dates[1]) should have execution records!
    assert set(pd.to_datetime(exec_df["trade_date"])) == {dates[1]}


def test_forward_state_replays_holding_sessions_avg_cost_peak_nav(tmp_path: Path) -> None:
    """rebuild_forward_state reconstructs holding_sessions/avg_costs/peak_prices/peak_nav."""
    root = tmp_path / "paper"
    sid = "etf_contrarian_fear_greed"
    intent1 = pd.DataFrame(
        [{"security_code": "512100.SH", "target_weight": 1.0, "intent_id": "i1"}]
    )
    write_forward_plan_v4(
        root,
        trade_date="2026-08-03",
        expected_execution_date="2026-08-04",
        strategy_id=sid,
        strategy_version="v1",
        action="REBALANCE",
        plan_status="READY",
        intent=intent1,
        carried_target=pd.DataFrame(columns=["security_code", "target_weight"]),
        planned_orders=pd.DataFrame(columns=["security_code", "target_weight"]),
        config_sha256="c1",
        data_bundle_sha256="b1",
        data_policy_id="dp1",
        evidence_set_id="e1",
        freeze_id="f1",
        release_sha256="r1",
        known_at="2026-08-03T16:00:00+08:00",
        decision_at="2026-08-03T16:05:00+08:00",
        decision_timing_version="t1",
        execution_window_start="2026-08-04T09:30:00+08:00",
        previous_settlement_sha256=None,
    )
    account = TargetWeightAccount(capital_base=100_000.0)
    account.on_session_start()
    exec1 = pd.DataFrame(
        [
            {
                "security_code": "512100.SH",
                "side": "buy",
                "filled_shares": 10_000.0,
                "execution_price": 5.0,
                "filled_notional": 50_000.0,
                "commission": 15.0,
                "exchange_fee": 5.0,
                "tax": 0.0,
                "slippage_cost": 0.0,
                "impact_cost": 0.0,
                "premium_discount_cost": 0.0,
                "total_fee": 20.0,
                "execution_status": "FILLED",
                "requested_notional": 50_000.0,
            }
        ]
    )
    account.apply_execution(exec1, 49_980.0, {"512100.SH": 10_000.0})
    account.close_day(
        pd.Timestamp("2026-08-04"),
        {"512100.SH": 5.2},
        {"512100.SH": 0.5},
        exec1,
        20.0,
    )
    settle_forward_plan_v4(
        root,
        planned_date="2026-08-03",
        settlement_date="2026-08-04",
        strategy_id=sid,
        execution=exec1,
        holdings=account.holdings_frame(),
        cash=account.cash_frame(),
        daily_pnl=account.daily_pnl(),
    )
    st1 = rebuild_forward_state(root, sid, capital_base=100_000.0)
    assert st1.holding_sessions == {"512100.SH": 1}
    assert st1.avg_costs["512100.SH"] == pytest.approx(5.0)
    assert st1.peak_prices["512100.SH"] == pytest.approx(5.2)
    assert st1.peak_nav == pytest.approx(49_980.0 + 52_000.0)

    # Simulate a legacy/corrupted state_v3.json missing core risk-control fields:
    # C1 includes peak_nav/avg_costs/holding_sessions/peak_prices in _CORE_STATE_KEYS,
    # so stripping them must trigger CACHE_REBUILT while faithfully replaying state.
    cache_path = root / f"strategy_id={sid}" / "state_v3.json"
    legacy_payload = json.loads(cache_path.read_text(encoding="utf-8"))
    for k in ("peak_nav", "avg_costs", "holding_sessions", "peak_prices"):
        legacy_payload.pop(k, None)
    cache_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
    st1_again = rebuild_forward_state(root, sid, capital_base=100_000.0)
    assert st1_again.cache_status == "CACHE_REBUILT"
    assert st1_again.holding_sessions == {"512100.SH": 1}


@pytest.mark.requires_strategy_lab
def test_daily_paper_portfolio_report_includes_settled_tables_and_hashes(tmp_path: Path) -> None:
    """Day-2 portfolio settlement surfaces settlement_artifact_path and renders in daily_report."""
    dates = pd.bdate_range("2026-08-03", periods=4)
    policy_path = tmp_path / "portfolio_policy.yaml"
    policy_path.write_text(
        """schema_version: portfolio_policy/1.0
portfolio_id: test_pf
allocation_mode: fixed_weight
breach_policy: cap_and_park_cash
strategy_weights:
  - {strategy_id: etf_fixed_income_plus, version: v1, weight: 1.0}
limits:
  max_total_exposure: 1.0
  max_single_etf_weight: 0.85
  max_clone_group_weight: 0.85
  max_sleeve_weight: 0.90
""",
        encoding="utf-8",
    )
    cfg = DailyPaperConfig(
        schema_version="daily_paper_config/1.0",
        book_id="test_pf_book",
        mode="paper",
        timezone="Asia/Shanghai",
        evidence_mode="engineering",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="etf_fixed_income_plus",
                version="v1",
                allocation=1.0,
                profile_id="fixed_income_static_v1",
            ),
        ),
        scenario=ExecutionScenario(
            scenario_id="std",
            execution_model="next_open",
            commission_rate=0.0003,
            exchange_fee_rate=0.0001,
            tax_rate=0.0,
            slippage_bps=1.0,
            participation_rate=0.05,
            min_trade_notional=100.0,
            lot_size=100,
            drift_threshold=0.0,
        ),
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        universe_memberships=REPO_ROOT / "config" / "universe_memberships.yaml",
        portfolio_policy=policy_path,
    )
    registry = discover_installed_strategy_registry(pd.DataFrame())

    # Day 1: plans
    d1_bundle = _make_synthetic_bundle(
        tmp_path / "b1",
        codes=["511010.SH", "518880.SH", "510880.SH", "513100.SH"],
        dates=dates[:1],
        price_map={
            "511010.SH": [100.0],
            "518880.SH": [5.0],
            "510880.SH": [3.0],
            "513100.SH": [1.5],
        },
    )
    m1 = run_daily_paper(
        cfg,
        provider=ParquetETFProvider(d1_bundle, require_manifest=True),
        registry=registry,
        target_date=dates[0].date().isoformat(),
    )
    assert m1["portfolio"]["portfolio_id"] == "test_pf"

    # Day 2: settles Day 1
    d2_bundle = _make_synthetic_bundle(
        tmp_path / "b2",
        codes=["511010.SH", "518880.SH", "510880.SH", "513100.SH"],
        dates=dates[:2],
        price_map={
            "511010.SH": [100.0, 100.1],
            "518880.SH": [5.0, 5.1],
            "510880.SH": [3.0, 3.05],
            "513100.SH": [1.5, 1.52],
        },
    )
    m2 = run_daily_paper(
        cfg,
        provider=ParquetETFProvider(d2_bundle, require_manifest=True),
        registry=registry,
        target_date=dates[1].date().isoformat(),
    )
    assert m2["portfolio"]["settlement_artifact_path"] is not None
    assert m2["portfolio"]["settlement_date"] == dates[1].date().isoformat()
    job_manifest = tmp_path / "state" / "jobs" / f"job_id={m2['job_id']}" / "manifest.json"
    report_dir = render_daily_report(job_manifest, tmp_path / "reports").parent
    manifest = json.loads((report_dir / "manifest.json").read_text(encoding="utf-8"))
    pf_html = (report_dir / "portfolio_id=test_pf.html").read_text(encoding="utf-8")
    assert "511010.SH" in pf_html
    assert any("settlement_manifest.json" in str(a.get("path", "")) for a in manifest["artifacts"])


@pytest.mark.requires_strategy_lab
def test_portfolio_backtest_universe_isolation_and_empty_signal_hold(tmp_path: Path) -> None:
    """Sub-strategies only see their own universe and EMPTY_SIGNAL/NO_REBALANCE holds weights."""
    dates = pd.bdate_range("2026-07-01", periods=15)
    bundle = _make_synthetic_bundle(
        tmp_path / "bundle",
        codes=["511010.SH", "518880.SH", "510880.SH", "513100.SH", "510300.SH"],
        dates=dates,
        price_map={
            "511010.SH": [100.0 + 0.02 * i for i in range(len(dates))],
            "518880.SH": [5.0 + 0.01 * i for i in range(len(dates))],
            "510880.SH": [3.0 + 0.005 * i for i in range(len(dates))],
            "513100.SH": [1.5 + 0.002 * i for i in range(len(dates))],
            "510300.SH": [4.0 + 0.1 * i for i in range(len(dates))],
        },
    )
    policy_path = tmp_path / "pf.yaml"
    policy_path.write_text(
        """schema_version: portfolio_policy/1.0
portfolio_id: iso_pf
allocation_mode: fixed_weight
breach_policy: cap_and_park_cash
strategy_weights:
  - {strategy_id: etf_fixed_income_plus, version: v1, weight: 1.0}
limits:
  max_total_exposure: 1.0
  max_single_etf_weight: 0.85
  max_clone_group_weight: 0.85
  max_sleeve_weight: 0.90
""",
        encoding="utf-8",
    )
    res = run_portfolio_backtest(
        policy_path=policy_path,
        provider=ParquetETFProvider(bundle, require_manifest=True),
        registry=discover_installed_strategy_registry(pd.DataFrame()),
        output_root=tmp_path / "pf_runs",
        run_id="iso_pf_run",
        start_date=dates[0].date().isoformat(),
        end_date=dates[-1].date().isoformat(),
        profile_map={"etf_fixed_income_plus/v1": "fixed_income_static_v1"},
        universe_memberships_path=REPO_ROOT / "config" / "universe_memberships.yaml",
    )
    run_dir = Path(res["run_dir"])
    holdings = pd.read_parquet(run_dir / "holdings.parquet")
    daily_pnl = pd.read_parquet(run_dir / "daily_portfolio_pnl.parquet")
    # 510300.SH is not in fixed_income_plus_4etf_pool and must never be held
    assert "510300.SH" not in set(holdings["security_code"].astype(str))
    # Subsequent NO_REBALANCE days (after initial T+1 execution) must hold positions
    assert (daily_pnl.iloc[1:]["capital_usage"] > 0.9).all()
    # NO_REBALANCE days must NOT trigger daily drift rebalancing executions
    exec_df = pd.read_parquet(run_dir / "execution.parquet")
    assert exec_df["trade_date"].nunique() == 1


def test_tencent_fetcher_uses_bfq_param_for_raw_adjust(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tencent fqkline/newfqkline requires explicit ',bfq' 6th field to return unadjusted rows."""
    import io

    from etf_strategy_admission.data.fetchers.failover import TencentFqklineFetcher

    seen_urls: list[str] = []

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    def _fake_urlopen(req: object, timeout: float = 30.0) -> _FakeResp:
        url = getattr(req, "full_url", str(req))
        seen_urls.append(url)
        payload = {
            "data": {
                "sh510300": {
                    "day": [
                        ["2026-08-03", "4.000", "4.050", "4.060", "3.990", "100000"],
                    ]
                }
            }
        }
        return _FakeResp(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    fetcher = TencentFqklineFetcher(pause=0.0)
    df = fetcher.fetch_daily("510300.SH", "2026-08-01", "2026-08-05", adjust="none")
    assert len(df) == 1
    assert seen_urls and "%2Cbfq" in seen_urls[0]


def test_parse_eastmoney_per_10_shares_dividend_and_align_split_ex_date() -> None:
    """Per-10-shares dividend text divides by 10; split record date T aligns to ex-date T+1."""
    from etf_strategy_admission.data.fetchers.failover import (
        align_corporate_actions_ex_dates,
        parse_eastmoney_corporate_actions_html,
    )

    html = """
    <table>
      <tr><th>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr>
      <tr><td>2026年</td><td>2026-01-16</td><td>2026-01-19</td><td>每10份派现金1.2300元</td><td>2026-01-27</td></tr>
      <tr><td>2025年</td><td>2025-01-16</td><td>2025-01-17</td><td>每份派现金0.0550元</td><td>2025-01-23</td></tr>
      <tr><td>2024年</td><td>2024-01-17</td><td>2024-01-18</td><td>0.6900</td><td>2024-01-23</td></tr>
    </table>
    <table>
      <tr><th>年份</th><th>拆分折算日</th><th>拆分类型</th><th>拆分折算比例</th></tr>
      <tr><td>2022年</td><td>2022-08-26</td><td>份额分拆</td><td>1:1.1454</td></tr>
    </table>
    """
    ca = parse_eastmoney_corporate_actions_html(html, "510500.SH", "2022-01-01", "2026-12-31")
    divs = ca.loc[ca["action_type"] == "cash_dividend"].set_index("ex_date")["cash_per_share"]
    assert float(divs.loc[pd.Timestamp("2026-01-19")]) == pytest.approx(0.123, abs=1e-6)
    assert float(divs.loc[pd.Timestamp("2025-01-17")]) == pytest.approx(0.055, abs=1e-6)
    assert float(divs.loc[pd.Timestamp("2024-01-18")]) == pytest.approx(0.069, abs=1e-6)

    # Market shows 510500 traded pre-split on 2022-08-26 and ex-split on 2022-08-29
    mkt_rows = [
        ("2022-08-25", 7.236, 0.2803),
        ("2022-08-26", 7.220, 0.2803),
        ("2022-08-29", 6.300, 0.3211),
        ("2026-01-16", 4.859, 0.4287),
        ("2026-01-19", 4.738, 0.4398),
    ]
    mkt = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp(dt),
                "security_code": "510500.SH",
                "close": px,
                "adj_factor": adj,
            }
            for dt, px, adj in mkt_rows
        ]
    )
    aligned = align_corporate_actions_ex_dates(ca, mkt)
    split_row = aligned.loc[aligned["action_type"] == "split"].iloc[0]
    assert pd.Timestamp(split_row["ex_date"]) == pd.Timestamp("2022-08-29")
    # Already-aligned dividend ex-date remains 2026-01-19
    div_dates = set(aligned.loc[aligned["action_type"] == "cash_dividend", "ex_date"])
    assert pd.Timestamp("2026-01-19") in div_dates


@pytest.mark.requires_strategy_lab
def test_portfolio_backtest_supports_versioned_profile_map_key(tmp_path: Path) -> None:
    """profile_map accepts 'strategy_id/version' keys for multi-version strategies."""
    dates = pd.bdate_range("2026-06-01", periods=35)
    bundle = _make_synthetic_bundle(
        tmp_path / "bundle_v2",
        codes=["510300.SH", "510500.SH", "518880.SH", "511010.SH"],
        dates=dates,
        price_map={
            "510300.SH": [4.0 + 0.02 * i for i in range(len(dates))],
            "510500.SH": [6.0 + 0.01 * i for i in range(len(dates))],
            "518880.SH": [5.0 + 0.015 * i for i in range(len(dates))],
            "511010.SH": [110.0 + 0.01 * i for i in range(len(dates))],
        },
    )
    policy_path = tmp_path / "pf_v2.yaml"
    policy_path.write_text(
        """schema_version: portfolio_policy/1.0
portfolio_id: pf_v2_key
allocation_mode: fixed_weight
breach_policy: cap_and_park_cash
strategy_weights:
  - {strategy_id: etf_momentum_return, version: v2, weight: 1.0}
limits:
  max_total_exposure: 1.0
  max_single_etf_weight: 1.0
  max_clone_group_weight: 1.0
  max_sleeve_weight: 1.0
""",
        encoding="utf-8",
    )
    res = run_portfolio_backtest(
        policy_path=policy_path,
        provider=ParquetETFProvider(bundle, require_manifest=True),
        registry=discover_installed_strategy_registry(pd.DataFrame()),
        output_root=tmp_path / "pf_v2_runs",
        run_id="pf_v2_run",
        start_date=dates[0].date().isoformat(),
        end_date=dates[-1].date().isoformat(),
        profile_map={"etf_momentum_return/v2": "analysis_v2_v2"},
    )
    assert res["status"] == "PASS"
