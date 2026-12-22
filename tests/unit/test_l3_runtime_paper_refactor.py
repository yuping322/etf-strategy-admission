"""Unit tests for M3a L3 runtime paper & state layer refactoring."""

from __future__ import annotations

import ast
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission import daily_paper, daily_report, forward, paper, paper_book
from etf_strategy_admission.artifacts import write_json
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.runtime import paper as rt_paper
from etf_strategy_admission.runtime import reporting as rt_reporting
from etf_strategy_admission.runtime import state as rt_state
from etf_strategy_admission.runtime.paper import portfolio_layer as rt_portfolio_layer
from etf_strategy_admission.runtime.paper import scheduler as rt_scheduler
from etf_strategy_admission.runtime.paper import settlement as rt_settlement
from etf_strategy_admission.runtime.reporting import daily_report as rt_daily_report
from etf_strategy_admission.runtime.state import forward as rt_forward
from etf_strategy_admission.runtime.state import legacy_replay as rt_legacy_replay

_FORBIDDEN_IMPORTS = ("runner", "rules", "governance", "portfolio.backtest", "cli")


def test_runtime_layer_has_no_forbidden_imports() -> None:
    runtime_root = Path(rt_paper.__file__).resolve().parents[1]
    assert runtime_root.name == "runtime"
    py_files = sorted(runtime_root.rglob("*.py"))
    assert py_files
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for forbidden in _FORBIDDEN_IMPORTS:
                        assert forbidden not in alias.name, (
                            f"{py_file} imports forbidden module {alias.name!r}"
                        )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                for forbidden in _FORBIDDEN_IMPORTS:
                    assert module != forbidden and not module.endswith(f".{forbidden}"), (
                        f"{py_file} imports from forbidden module {module!r}"
                    )


def test_facades_reexport_canonical_runtime_symbols() -> None:
    assert paper._hash_frame is rt_legacy_replay._hash_frame
    assert paper.write_paper_session is rt_legacy_replay.write_paper_session
    assert paper_book.PaperBookConfig is rt_legacy_replay.PaperBookConfig
    assert paper_book.replay_paper_book is rt_legacy_replay.replay_paper_book
    assert paper_book.write_t_session is rt_legacy_replay.write_t_session
    assert paper_book.settle_t1_session is rt_legacy_replay.settle_t1_session

    assert forward.ForwardState is rt_forward.ForwardState
    assert forward.ForwardStateCorruptionError is rt_forward.ForwardStateCorruptionError
    assert forward.write_forward_plan_v4 is rt_forward.write_forward_plan_v4
    assert forward.settle_forward_plan_v4 is rt_forward.settle_forward_plan_v4
    assert forward.load_forward_daily_pnl is rt_forward.load_forward_daily_pnl
    assert forward.rebuild_forward_state is rt_forward.rebuild_forward_state
    assert rt_state.ForwardState is rt_forward.ForwardState

    assert rt_reporting.render_daily_report is rt_daily_report.render_daily_report
    assert daily_paper.DailyPaperConfig is rt_scheduler.DailyPaperConfig
    assert daily_paper.load_daily_config is rt_scheduler.load_daily_config
    assert daily_paper._run_portfolio_layer is rt_portfolio_layer._run_portfolio_layer
    assert (
        daily_paper.synthesize_missing_corporate_actions_from_adj_factor
        is rt_settlement.synthesize_missing_corporate_actions_from_adj_factor
    )
    assert callable(daily_report.render_daily_report)


def test_f14_portfolio_layer_propagates_forward_state_corruption_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_path = tmp_path / "portfolio_policy.yaml"
    policy_path.write_text(
        """
schema_version: portfolio_policy/1.0
portfolio_id: test_pf
allocation_mode: inv_vol
breach_policy: cap_and_park_cash
strategy_weights:
  - strategy_id: strat_a
    version: v1
    weight: 1.0
vol_target_overlay:
  enabled: true
  lookback: 20
""".strip(),
        encoding="utf-8",
    )
    config = daily_paper.DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="test_book",
        initial_capital=1_000_000.0,
        strategies=(
            daily_paper.StrategyAllocation(
                strategy_id="strat_a",
                version="v1",
                allocation=1.0,
                profile_id="jk2bt_v1",
                enabled=True,
            ),
        ),
        scenario=ExecutionScenario(
            scenario_id="paper_next_open_v1",
            execution_model="next_open",
            commission_rate=0.0003,
            exchange_fee_rate=0.0001,
            tax_rate=0.0,
            slippage_bps=1.0,
            impact_bps=0.0,
            premium_discount_bps=0.0,
            participation_rate=0.02,
            min_trade_notional=10_000.0,
            lot_size=100,
            auto_size_down_for_fees=True,
            policy_id="etf_execution_policy",
            policy_version="2.0",
        ),
    )

    def _raise_corruption(*args: object, **kwargs: object) -> pd.DataFrame:
        raise forward.ForwardStateCorruptionError("simulated ledger corruption")

    monkeypatch.setattr(rt_portfolio_layer, "load_forward_daily_pnl", _raise_corruption)

    as_of = pd.Timestamp("2026-08-03")
    prices = pd.DataFrame(
        [
            {
                "trade_date": as_of,
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "volume": 1_000_000.0,
            }
        ]
    )
    instruments = pd.DataFrame(
        [{"security_code": "510300.SH", "name": "CSI300", "asset_class": "equity"}]
    )
    strat_session = tmp_path / "state" / "paper" / "strategy_id=strat_a" / "trade_date=2026-08-03"
    strat_session.mkdir(parents=True)
    pd.DataFrame([{"security_code": "510300.SH", "target_weight": 0.5}]).to_parquet(
        strat_session / "target_portfolio_intent.parquet", index=False
    )
    write_json(strat_session / "plan_manifest.json", {"action": "REBALANCE"})

    with pytest.raises(forward.ForwardStateCorruptionError, match="simulated ledger corruption"):
        rt_portfolio_layer._run_portfolio_layer(
            config=config,
            policy_path=policy_path,
            strategy_results=[
                {
                    "strategy_id": "strat_a",
                    "version": "v1",
                    "status": "PASS",
                    "artifact_path": str(strat_session),
                }
            ],
            instruments=instruments,
            frames={"etf_market_daily": prices},
            as_of=as_of,
            calendar=pd.DatetimeIndex([as_of, pd.Timestamp("2026-08-04")]),
            state_root=tmp_path / "state",
            bundle_hash="abc123",
            registry_hash="def456",
        )


def test_f18_sort_values_use_mergesort() -> None:
    targets = [
        Path(rt_paper.__file__).resolve().parent / "portfolio_layer.py",
        Path(rt_paper.__file__).resolve().parent / "scheduler.py",
        Path(rt_paper.__file__).resolve().parent / "settlement.py",
        Path(rt_daily_report.__file__).resolve(),
        Path(rt_forward.__file__).resolve(),
        Path(rt_legacy_replay.__file__).resolve(),
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "sort_values"
            ):
                kind_kw = [kw for kw in node.keywords if kw.arg == "kind"]
                assert kind_kw, f"{path}:{node.lineno} missing kind='mergesort' in sort_values()"
                assert (
                    isinstance(kind_kw[0].value, ast.Constant)
                    and kind_kw[0].value.value == "mergesort"
                ), f"{path}:{node.lineno} must use kind='mergesort'"
