"""Minimal reproduction unit tests for ESA red-team audit regressions."""

from __future__ import annotations

import ast
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.accounting.target_weight import TargetWeightAccount
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.execution.simulator import execute_rebalance
from etf_strategy_admission.models import ExecutionScenario

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_ashare_equity_etf_forced_t1_even_if_marked_t0() -> None:
    """A-share domestic equity ETFs must stay T+1 locked even if misconfigured as T+0."""
    inst = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "asset_class": "equity",
                "cross_border": False,
                "settlement_cycle": "T+0",
            },
            {
                "security_code": "513100.SH",
                "asset_class": "equity",
                "cross_border": True,
                "settlement_cycle": "T+0",
            },
            {
                "security_code": "511880.SH",
                "asset_class": "money_market",
                "cross_border": False,
                "settlement_cycle": "T+0",
            },
            {
                "security_code": "518880.SH",
                "asset_class": "commodity",
                "cross_border": False,
                "settlement_cycle": "T+0",
            },
        ]
    )
    records = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "side": "buy",
                "execution_status": "FILLED",
                "filled_shares": 1000.0,
                "execution_price": 4.0,
            },
            {
                "security_code": "513100.SH",
                "side": "buy",
                "execution_status": "FILLED",
                "filled_shares": 1000.0,
                "execution_price": 1.5,
            },
            {
                "security_code": "511880.SH",
                "side": "buy",
                "execution_status": "FILLED",
                "filled_shares": 100.0,
                "execution_price": 100.0,
            },
            {
                "security_code": "518880.SH",
                "side": "buy",
                "execution_status": "FILLED",
                "filled_shares": 500.0,
                "execution_price": 5.0,
            },
        ]
    )
    acct = TargetWeightAccount(capital_base=100_000.0)
    acct.apply_execution(
        records,
        cash_after=82_000.0,
        holdings_after={
            "510300.SH": 1000.0,
            "513100.SH": 1000.0,
            "511880.SH": 100.0,
            "518880.SH": 500.0,
        },
        instrument_master=inst,
    )
    # Domestic A-share equity ETF MUST be locked (T+1 enforced)
    assert acct.locked_shares.get("510300.SH", 0.0) == pytest.approx(1000.0)
    # Compliant cross-border, money-market, and commodity ETFs remain T+0 unlocked
    assert acct.locked_shares.get("513100.SH", 0.0) == 0.0
    assert acct.locked_shares.get("511880.SH", 0.0) == 0.0
    assert acct.locked_shares.get("518880.SH", 0.0) == 0.0


def test_execution_min_commission_floor_zero_stamp_duty_and_lot_rounding() -> None:
    """Small ETF trade enforces min_commission floor, zero stamp duty, and 100-share lots."""
    trade_date = pd.Timestamp("2025-05-06")
    bars = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "open": 3.50,
                "close": 3.50,
                "amount": 500_000_000.0,
            }
        ]
    )
    inst = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "asset_subtype": "broad_equity",
                "listing_date": pd.Timestamp("2012-05-28"),
            }
        ]
    )
    scenario = ExecutionScenario(
        scenario_id="min_comm_test",
        commission_rate=0.0001,
        min_commission=5.0,
        exchange_fee_rate=0.0,
        tax_rate=0.0,
        slippage_bps=0.0,
        min_trade_notional=100.0,
        lot_size=100,
    )
    # Exact cash to buy 1000 shares (3500 CNY) -> auto_size_down_for_fees must account for 5 CNY
    res = execute_rebalance(
        run_id="r1",
        strategy_id="s1",
        strategy_version="1.0",
        intent_id="i1",
        trade_date=trade_date,
        execution_bars=bars,
        current_prices={"510300.SH": 3.50},
        target_weights={"510300.SH": 1.0},
        current_holdings={},
        cash=3500.0,
        scenario=scenario,
        nav=3500.0,
        instrument_master=inst,
    )
    row = res.records.iloc[0]
    assert row["execution_status"] in {"FILLED", "PARTIAL"}
    assert row["filled_shares"] == 900.0
    assert int(row["filled_shares"]) % 100 == 0
    assert row["commission"] == pytest.approx(5.0)
    assert row["tax"] == 0.0
    assert res.cash_after >= 0.0


def test_ex_split_and_ex_dividend_do_not_falsely_trigger_limit_down() -> None:
    """Corporate-action ex-date drops must not falsely trigger LIMIT_DOWN_LOCKED."""
    trade_date = pd.Timestamp("2025-05-06")
    bars = pd.DataFrame(
        [
            {
                "security_code": "510880.SH",
                "open": 2.00,
                "close": 2.00,
                "prev_close": 4.00,
                "prev_adj_factor": 1.0,
                "adj_factor": 2.0,
                "amount": 500_000_000.0,
            }
        ]
    )
    inst = pd.DataFrame(
        [
            {
                "security_code": "510880.SH",
                "asset_subtype": "dividend_equity",
                "listing_date": pd.Timestamp("2007-01-18"),
            }
        ]
    )
    scenario = ExecutionScenario(
        scenario_id="ex_split_test",
        commission_rate=0.0001,
        exchange_fee_rate=0.0,
        tax_rate=0.0,
        slippage_bps=0.0,
        min_trade_notional=100.0,
        lot_size=100,
    )
    res = execute_rebalance(
        run_id="r_split",
        strategy_id="s1",
        strategy_version="1.0",
        intent_id="i_split",
        trade_date=trade_date,
        execution_bars=bars,
        current_prices={"510880.SH": 2.00},
        target_weights={},
        current_holdings={"510880.SH": 1000.0},
        cash=0.0,
        scenario=scenario,
        nav=2000.0,
        instrument_master=inst,
    )
    row = res.records.iloc[0]
    assert row["execution_status"] == "FILLED"
    assert row["reject_reason"] == ""
    assert row["filled_shares"] == 1000.0


def test_strategy_data_view_tz_aware_as_of_comparison_safe() -> None:
    """StrategyDataView must compare tz-aware as_of against tz-naive trade_date/ex_date."""
    prices = pd.DataFrame(
        [
            {"trade_date": "2025-05-05", "security_code": "510300.SH", "close": 4.0},
            {"trade_date": "2025-05-06", "security_code": "510300.SH", "close": 4.1},
        ]
    )
    inst = pd.DataFrame([{"security_code": "510300.SH", "asset_type": "etf"}])
    ca = pd.DataFrame(
        [{"ex_date": "2025-05-06", "security_code": "510300.SH", "action_type": "cash_dividend"}]
    )
    tz_as_of = pd.Timestamp("2025-05-06", tz="Asia/Shanghai")
    view = StrategyDataView(
        _price_frame=prices,
        _instrument_frame=inst,
        as_of=tz_as_of,
        known_cutoff=tz_as_of,
        _dataset_frames={"corporate_actions": ca},
    )
    assert len(view.prices()) == 2

    # Future ex_date must still fail closed with ValueError
    future_ca = pd.DataFrame(
        [{"ex_date": "2025-05-07", "security_code": "510300.SH", "action_type": "cash_dividend"}]
    )
    with pytest.raises(ValueError, match="future ex_date"):
        StrategyDataView(
            _price_frame=prices,
            _instrument_frame=inst,
            as_of=tz_as_of,
            known_cutoff=tz_as_of,
            _dataset_frames={"corporate_actions": future_ca},
        )


def test_esa_strict_json_and_zero_silent_except_pass() -> None:
    """Enforce allow_nan=False on JSON serialization and zero silent except Exception: pass."""
    json_violations: list[str] = []
    except_violations: list[str] = []

    for root in (REPO_ROOT / "src", REPO_ROOT / "scripts"):
        if not root.exists():
            continue
        for py_path in sorted(root.rglob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            rel = py_path.relative_to(REPO_ROOT)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"dump", "dumps"}
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "json"
                ):
                    allow_nan_kw = [kw for kw in node.keywords if kw.arg == "allow_nan"]
                    if (
                        not allow_nan_kw
                        or not isinstance(allow_nan_kw[0].value, ast.Constant)
                        or allow_nan_kw[0].value.value is not False
                    ):
                        json_violations.append(f"{rel}:{node.lineno}")
                if isinstance(node, ast.ExceptHandler):
                    if (
                        len(node.body) == 1
                        and isinstance(node.body[0], ast.Pass)
                        and (
                            node.type is None
                            or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
                        )
                    ):
                        except_violations.append(f"{rel}:{node.lineno}")

    assert not json_violations, f"json.dump/dumps missing allow_nan=False: {json_violations}"
    assert not except_violations, f"Silent except Exception: pass found: {except_violations}"


def test_is_t0_eligible_instrument_matches_production_catalog() -> None:
    from types import SimpleNamespace

    import yaml

    from etf_strategy_admission.accounting.target_weight import is_t0_eligible_instrument

    raw = yaml.safe_load(
        (REPO_ROOT / "config" / "instrument_catalog.yaml").read_text(encoding="utf-8")
    )
    entries = raw["instruments"] if isinstance(raw, dict) and "instruments" in raw else raw
    rows = list(entries.values()) if isinstance(entries, dict) else list(entries)
    t0_rows = [r for r in rows if r.get("settlement_cycle") == "T+0"]
    dom_eq_rows = [
        r for r in rows if r.get("product_type") == "domestic_equity" and not r.get("cross_border")
    ]
    assert len(t0_rows) == 24
    assert len(dom_eq_rows) > 0
    for row in t0_rows:
        assert is_t0_eligible_instrument(SimpleNamespace(**row)) is True, row
    for row in dom_eq_rows:
        assert is_t0_eligible_instrument(SimpleNamespace(**row)) is False, row


# ==============================================================================
# Round 2 & 3 Red-Team Regression Tests (rebased onto R17 / 23b4045)
# ==============================================================================


def test_r2_02_small_odd_lot_sell_with_min_commission_never_causes_negative_cash() -> None:
    """R2-02: Sell proceeds < min_commission with 0 cash must reject instead of negative cash."""
    trade_date = pd.Timestamp("2025-03-03")
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "asset_class": "equity",
                "settlement_cycle": "T+1",
                "listing_date": pd.Timestamp("2015-01-01"),
                "delisting_date": pd.NaT,
            }
        ]
    )
    bars = pd.DataFrame(
        [
            {
                "trade_date": trade_date,
                "security_code": "510300.SH",
                "open": 1.0,
                "close": 1.0,
                "amount": 1_000_000.0,
            }
        ]
    )
    scenario = ExecutionScenario(
        scenario_id="r2_02_min_comm",
        scenario_role="primary",
        commission_rate=0.0001,
        min_commission=5.0,
        exchange_fee_rate=0.0,
        tax_rate=0.0,
        slippage_bps=0.0,
        impact_bps=0.0,
        lot_size=100,
    )
    res = execute_rebalance(
        run_id="r2_02",
        strategy_id="test",
        strategy_version="v1",
        intent_id="i1",
        trade_date=trade_date,
        current_prices={"510300.SH": 1.0},
        execution_bars=bars,
        target_weights={},
        current_holdings={"510300.SH": 3.0},
        cash=0.0,
        scenario=scenario,
        nav=3.0,
        instrument_master=instruments,
    )
    assert res.cash_after >= 0.0
    assert res.records.iloc[0]["reject_reason"] == "INSUFFICIENT_CASH"
    acct = TargetWeightAccount(capital_base=100.0, cash=0.0, holdings={"510300.SH": 3.0})
    acct.apply_execution(
        res.records, res.cash_after, res.holdings_after, instrument_master=instruments
    )
    assert acct.cash >= 0.0


def test_r2_03_build_simulated_target_orders_handles_tz_aware_trade_date() -> None:
    """R2-03: _build_simulated_target_orders must accept Asia/Shanghai tz-aware trade_date."""
    from zoneinfo import ZoneInfo

    from etf_strategy_admission.runtime.paper.settlement import _build_simulated_target_orders
    from etf_strategy_admission.runtime.state.forward import ForwardState

    tz = ZoneInfo("Asia/Shanghai")
    prices = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2025-03-03", tz=tz),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.05,
            }
        ]
    )
    target = pd.DataFrame([{"security_code": "510300.SH", "target_weight": 0.5}])
    state = ForwardState(
        last_plan_date=None,
        last_settled_date=None,
        last_rebalance_date=None,
        last_target_snapshot="",
        cash=100_000.0,
        holdings={},
        nav=100_000.0,
        last_settlement_sha256="",
        replay_sha256="",
    )
    scenario = ExecutionScenario(scenario_id="r2_03", scenario_role="primary")
    orders = _build_simulated_target_orders(
        target,
        prices=prices,
        as_of=pd.Timestamp("2025-03-03"),
        state=state,
        scenario=scenario,
    )
    assert len(orders) == 1
    assert abs(float(orders.iloc[0]["t_close_reference_price"]) - 4.05) < 1e-9


def test_r2_01_settlement_wires_ex_reference_price_on_split_day(tmp_path: Path) -> None:
    """R2-01: _settle_one_v4 injects ex_reference_price on split days."""
    from etf_strategy_admission.config import StrategyAllocation
    from etf_strategy_admission.runtime.paper.scheduler import DailyPaperConfig
    from etf_strategy_admission.runtime.paper.settlement import _settle_one_v4
    from etf_strategy_admission.runtime.state.forward import ForwardState, write_forward_plan_v4

    plan_dt = pd.Timestamp("2025-03-03")
    settle_dt = pd.Timestamp("2025-03-04")
    prices = pd.DataFrame(
        [
            {
                "trade_date": plan_dt,
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 5e7,
            },
            {
                "trade_date": settle_dt,
                "security_code": "510300.SH",
                "open": 2.0,
                "close": 2.0,
                "prev_close": 4.0,
                "amount": 5e7,
            },
        ]
    )
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "asset_class": "equity",
                "settlement_cycle": "T+1",
                "listing_date": pd.Timestamp("2015-01-01"),
                "delisting_date": pd.NaT,
            }
        ]
    )
    ca = pd.DataFrame(
        [
            {
                "ex_date": settle_dt,
                "security_code": "510300.SH",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
            }
        ]
    )
    target = pd.DataFrame(
        [{"security_code": "510300.SH", "target_weight": 0.0, "exposure_multiplier": 1.0}]
    )
    plan_session = write_forward_plan_v4(
        tmp_path,
        trade_date=plan_dt.date().isoformat(),
        expected_execution_date=settle_dt.date().isoformat(),
        strategy_id="test_strat",
        strategy_version="v1",
        action="REBALANCE",
        plan_status="READY",
        intent=target,
        carried_target=target,
        planned_orders=pd.DataFrame(columns=["security_code", "target_weight"]),
        config_sha256="0" * 64,
        data_bundle_sha256="0" * 64,
        data_policy_id="p",
        evidence_set_id="e",
        freeze_id="f",
        release_sha256="r",
        known_at="2025-03-03T16:00:00+08:00",
        decision_at="2025-03-03T16:00:00+08:00",
        decision_timing_version="historical_t_close_1600/v1",
        execution_window_start="2025-03-04T09:30:00+08:00",
        previous_settlement_sha256="",
    )
    state = ForwardState(
        last_plan_date=None,
        last_settled_date=None,
        last_rebalance_date=None,
        last_target_snapshot="",
        cash=0.0,
        holdings={"510300.SH": 10_000.0},
        nav=40_000.0,
        last_settlement_sha256="",
        replay_sha256="",
    )
    alloc = StrategyAllocation(
        strategy_id="test_strat",
        version="v1",
        allocation=1.0,
        profile_id="default",
    )
    cfg = DailyPaperConfig(
        schema_version="daily_paper/4.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path,
        report_dir=tmp_path,
        mode="paper",
        book_id="r2_01_book",
        strategies=(alloc,),
        initial_capital=40_000.0,
        scenario=ExecutionScenario(scenario_id="r2_01", scenario_role="primary", lot_size=100),
    )
    metrics = _settle_one_v4(
        cfg,
        alloc,
        tmp_path,
        state,
        plan_session=plan_session,
        settlement_date=settle_dt,
        processing_session=settle_dt,
        prices=prices,
        instruments=instruments,
        corporate_actions=ca,
    )
    assert metrics["filled_notional"] > 35_000.0


def test_r3_01_simulator_rejects_nan_or_negative_weights_and_handles_dup_bars() -> None:
    """R3-01: Raise ValueError on NaN/negative target weights & dedup execution_bars."""
    scenario = ExecutionScenario(
        scenario_id="s_r3_01",
        scenario_role="primary",
        commission_rate=0.0001,
        exchange_fee_rate=0.0,
        tax_rate=0.0,
        slippage_bps=0.0,
        impact_bps=0.0,
        premium_discount_bps=0.0,
        min_commission=0.0,
        min_trade_notional=100.0,
        lot_size=100,
        participation_rate=0.25,
        drift_threshold=0.0,
        cash_buffer=0.0,
    )
    inst = pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "listing_date": [pd.Timestamp("2020-01-01")],
            "asset_class": ["equity"],
            "settlement_cycle": ["T+1"],
        }
    )
    dup_bars = pd.DataFrame(
        {
            "security_code": ["510300.SH", "510300.SH"],
            "open": [4.0, 4.0],
            "close": [4.0, 4.0],
            "amount": [1e9, 1e9],
        }
    )
    with pytest.raises(ValueError, match="target_weight"):
        execute_rebalance(
            run_id="r",
            strategy_id="s",
            strategy_version="1.0",
            intent_id="i1",
            trade_date=pd.Timestamp("2025-01-06"),
            current_prices={"510300.SH": 4.0},
            execution_bars=dup_bars,
            target_weights={"510300.SH": float("nan")},
            current_holdings={},
            cash=100_000.0,
            scenario=scenario,
            nav=100_000.0,
            instrument_master=inst,
        )

    with pytest.raises(ValueError, match="target_weight"):
        execute_rebalance(
            run_id="r",
            strategy_id="s",
            strategy_version="1.0",
            intent_id="i2",
            trade_date=pd.Timestamp("2025-01-06"),
            current_prices={"510300.SH": 4.0},
            execution_bars=dup_bars,
            target_weights={"510300.SH": 1.2, "510500.SH": -0.5},
            current_holdings={},
            cash=100_000.0,
            scenario=scenario,
            nav=100_000.0,
            instrument_master=inst,
        )

    res_ok = execute_rebalance(
        run_id="r",
        strategy_id="s",
        strategy_version="1.0",
        intent_id="i3",
        trade_date=pd.Timestamp("2025-01-06"),
        current_prices={"510300.SH": 4.0},
        execution_bars=dup_bars,
        target_weights={"510300.SH": 0.5},
        current_holdings={},
        cash=100_000.0,
        scenario=scenario,
        nav=100_000.0,
        instrument_master=inst,
    )
    assert res_ok.records.iloc[0]["execution_status"] == "FILLED"
    assert res_ok.cash_after >= 0.0


def test_r3_02_absorption_ratio_sanitizes_inf_without_runtime_warning() -> None:
    """R3-02: compute_absorption_ratio_zscore must sanitize +/-inf without RuntimeWarning."""
    import warnings

    import numpy as np

    from etf_strategy_admission.portfolio.enhancements import compute_absorption_ratio_zscore

    rng = np.random.default_rng(7)
    df = pd.DataFrame(
        rng.normal(0.0, 0.01, size=(180, 5)),
        columns=[f"E{i}" for i in range(5)],
    )
    df.iloc[150, 0] = np.inf
    df.iloc[155, 1] = -np.inf
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        z = compute_absorption_ratio_zscore(df)
    assert z is None or np.isfinite(z)


def test_r3_03_fpe_bridge_enforces_finite_weights_and_defensive_sleeve_cap() -> None:
    """R3-03: compute_lookthrough_asset_exposure ignores non-finite inputs & honors sleeve cap."""
    from etf_strategy_admission.portfolio.fpe_bridge import compute_lookthrough_asset_exposure

    out = compute_lookthrough_asset_exposure(
        strategy_budgets={"s1": 1.0, "s_bad": float("nan")},
        strategy_target_weights={
            "s1": {
                "513100.SH": 0.60,
                "511010.SH": 0.25,
                "510300.SH": float("inf"),
            },
            "s_bad": {"510500.SH": 0.50},
        },
        sleeve_by_code={"513100.SH": "qdii", "511010.SH": "bond", "510300.SH": "equity"},
        max_single_etf_weight=0.40,
        max_sleeve_weights={"bond": 0.25},
        nav_premium_by_code={"513100.SH": 0.05},
        max_qdii_premium_pct=0.03,
        cross_border_codes={"513100.SH"},
        defensive_overflow_code="511010.SH",
    )
    assert out["etf_weights"].get("511010.SH", 0.0) <= 0.25 + 1e-6
    assert out["gross_invested"] <= 1.0 + 1e-6
    assert out["cash_weight"] >= 0.0


