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

