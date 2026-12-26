from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.config import load_config
from etf_strategy_admission.runner import evaluate_config
from etf_strategy_admission.runner_support import fixture_provider, fixture_registry


def test_fixture_run_produces_immutable_outputs(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    raw = load_config(source / "config" / "admission.fixture.yaml")
    config = raw.__class__(
        schema_version=raw.schema_version,
        run_id="integration_fixture",
        mode=raw.mode,
        start=raw.start,
        end=raw.end,
        as_of=raw.as_of,
        output_root=tmp_path / "runs",
        allocations=raw.allocations,
        primary_scenario=raw.primary_scenario,
        scenarios=raw.scenarios,
        benchmark_id=raw.benchmark_id,
        strict=raw.strict,
        decision_rule_set=raw.decision_rule_set,
        fail_closed=raw.fail_closed,
    )
    result = evaluate_config(
        config, project_root=source, provider=fixture_provider(), registry=fixture_registry(source)
    )
    assert (result / "manifest.json").exists()
    assert (result / "decision_table.csv").exists()
    requirements_validation = (
        result / "strategies" / "etf_momentum_rsrs_fixture" / "data_requirements_validation.json"
    )
    assert requirements_validation.exists()
    assert json.loads(requirements_validation.read_text(encoding="utf-8"))["status"] == "PASS"
    daily = pd.read_parquet(
        result / "strategies" / "etf_momentum_rsrs_fixture" / "daily_portfolio_pnl.parquet"
    )
    assert not daily.empty
    assert float(daily["capital_usage"].max()) <= 1.000000001
    decision_row = pd.read_csv(result / "decision_table.csv").iloc[0]
    # C6 fail-closed: v1 config without v2 evaluation_rule_board yields DataBlocked
    assert decision_row["admission_decision"] == "DataBlocked"
    assert decision_row["hard_block_codes"] == "empty_evaluation_rule_board"


@pytest.mark.requires_strategy_lab
def test_registry_discovers_strategy_bundles_without_core_strategy_list() -> None:
    source = Path(__file__).parents[2]
    registry = fixture_registry(source)
    assert {item.strategy_id for item in registry.list()} >= {
        "etf_momentum_classic",
        "etf_momentum_r2",
        "etf_momentum_rsrs",
        "etf_bbi_broad",
        "etf_industry_rotation",
        "etf_epo_lowcorr",
        "etf_premium_discount",
        "etf_momentum_return",
    }
    assert all("/strategies/" in str(item.card_path) for item in registry.list())
    assert all(item.data_requirements_path is not None for item in registry.list())


def test_multiscenario_run_keeps_accounts_separate(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    raw = load_config(source / "config" / "admission.multiscenario.fixture.yaml")
    config = raw.__class__(
        schema_version=raw.schema_version,
        run_id="integration_multiscenario",
        mode=raw.mode,
        start=raw.start,
        end=raw.end,
        as_of=raw.as_of,
        output_root=tmp_path / "runs",
        allocations=raw.allocations,
        primary_scenario=raw.primary_scenario,
        scenarios=raw.scenarios,
        benchmark_id=raw.benchmark_id,
        strict=raw.strict,
        decision_rule_set=raw.decision_rule_set,
        fail_closed=raw.fail_closed,
    )
    result = evaluate_config(
        config, project_root=source, provider=fixture_provider(), registry=fixture_registry(source)
    )
    scenario_root = result / "strategies" / "etf_momentum_rsrs_fixture" / "scenarios"
    assert {path.name for path in scenario_root.iterdir()} == {
        "next_open_base",
        "next_open_stress",
    }
    base = pd.read_parquet(scenario_root / "next_open_base" / "daily_portfolio_pnl.parquet")
    stress = pd.read_parquet(scenario_root / "next_open_stress" / "daily_portfolio_pnl.parquet")
    assert not base["nav"].equals(stress["nav"])


@pytest.mark.requires_strategy_lab
def test_six_strategy_bundles_run_end_to_end(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    raw = load_config(source / "config" / "admission.six_families.fixture.yaml")
    config = raw.__class__(
        schema_version=raw.schema_version,
        run_id="integration_six_families",
        mode=raw.mode,
        start=raw.start,
        end=raw.end,
        as_of=raw.as_of,
        output_root=tmp_path / "runs",
        allocations=raw.allocations,
        primary_scenario=raw.primary_scenario,
        scenarios=raw.scenarios,
        benchmark_id=raw.benchmark_id,
        strict=raw.strict,
        decision_rule_set=raw.decision_rule_set,
        fail_closed=raw.fail_closed,
    )
    result = evaluate_config(
        config, project_root=source, provider=fixture_provider(), registry=fixture_registry(source)
    )
    expected = {
        "etf_bbi_broad",
        "etf_epo_lowcorr",
        "etf_industry_rotation",
        "etf_momentum_classic",
        "etf_momentum_r2",
        "etf_momentum_rsrs",
    }
    strategy_root = result / "strategies"
    assert {path.name for path in strategy_root.iterdir()} == expected
    for strategy_id in expected:
        strategy_dir = strategy_root / strategy_id
        assert (strategy_dir / "runtime_spec.json").exists()
        assert (strategy_dir / "data_requirements_validation.json").exists()
        assert (strategy_dir / "daily_portfolio_pnl.parquet").exists()
