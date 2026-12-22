"""Unit tests for the L1 admission subpackage and F-13/F-16/F-17 fixes."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission import periodic as periodic_facade
from etf_strategy_admission import runner as runner_facade
from etf_strategy_admission.admission import (
    evaluate_config,
    longitudinal_board,
    review_forward_periodically,
    review_strategy_periodically,
    run_periodic_review,
)
from etf_strategy_admission.admission import periodic as l1_periodic
from etf_strategy_admission.admission.engine import (
    _PreparedFrame,
    _run_strategy_scenario,
    _write_report,
)
from etf_strategy_admission.config import AdmissionConfig, StrategyAllocation
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.runner_support import fixture_provider, fixture_registry
from etf_strategy_admission.runtime_spec import RuntimeSpec


def _sample_daily_pnl(sessions: int = 25) -> pd.DataFrame:
    dates = pd.date_range("2026-01-02", periods=sessions, freq="B")
    return pd.DataFrame(
        {
            "trade_date": dates,
            "net_return": [0.002] * sessions,
            "capital_usage": [0.5] * sessions,
            "fill_ratio": [0.9] * sessions,
            "valid_forward_session": [True] * sessions,
            "data_valid": [True] * sessions,
        }
    )


def test_facades_reexport_l1_symbols() -> None:
    assert runner_facade.evaluate_config is evaluate_config
    assert periodic_facade.run_periodic_review is run_periodic_review
    assert periodic_facade.review_forward_periodically is review_forward_periodically
    assert periodic_facade.review_strategy_periodically is review_strategy_periodically
    assert periodic_facade.longitudinal_board is longitudinal_board


def test_admission_layer_has_no_forbidden_imports() -> None:
    pkg_dir = Path("src/etf_strategy_admission/admission")
    forbidden = ("runtime", "daily_paper", "portfolio.backtest", "cli")
    py_files = sorted(pkg_dir.rglob("*.py"))
    assert py_files
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for bad in forbidden:
                        assert alias.name != bad and not alias.name.startswith(f"{bad}."), (
                            f"{py_file} imports forbidden module {alias.name}"
                        )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for bad in forbidden:
                    if bad == "runtime":
                        assert mod != "runtime" and not mod.endswith(".runtime"), (
                            f"{py_file} imports forbidden module {mod}"
                        )
                    else:
                        assert bad not in mod.split(".") and bad not in mod, (
                            f"{py_file} imports forbidden module {mod}"
                        )


def test_f13_manifest_written_in_staging_before_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    real_artifact_hashes = l1_periodic.artifact_hashes
    real_publish_run = l1_periodic.publish_run

    def spy_artifact_hashes(root: Path) -> dict[str, str]:
        events.append(f"artifact_hashes:{root.parent.name}")
        return real_artifact_hashes(root)

    def spy_publish_run(staging: Path, final: Path) -> None:
        manifest_path = staging / "manifest.json"
        assert manifest_path.exists(), "manifest.json must exist in staging before publish_run"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert "artifacts" in payload and payload["artifacts"], (
            "manifest.json must contain computed artifacts before publish_run"
        )
        events.append("publish_run")
        real_publish_run(staging, final)

    monkeypatch.setattr(l1_periodic, "artifact_hashes", spy_artifact_hashes)
    monkeypatch.setattr(l1_periodic, "publish_run", spy_publish_run)

    final = run_periodic_review(
        _sample_daily_pnl(),
        output_root=tmp_path,
        run_id="f13_ok",
        strategy_id="strat_a",
        strategy_version="1.0",
        forward=True,
    )
    assert events == ["artifact_hashes:.staging", "publish_run"]
    manifest = json.loads((final / "manifest.json").read_text(encoding="utf-8"))
    assert "run_status.json" in manifest["artifacts"]
    assert "report.md" in manifest["artifacts"]
    assert not (tmp_path / ".staging" / "f13_ok").exists()


def test_f13_publish_failure_does_not_write_to_moved_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_publish_run(staging: Path, final: Path) -> None:
        staging.rename(final)
        raise OSError("simulated failure after staging move")

    monkeypatch.setattr(l1_periodic, "publish_run", failing_publish_run)

    with pytest.raises(OSError, match="simulated failure after staging move"):
        run_periodic_review(
            _sample_daily_pnl(),
            output_root=tmp_path,
            run_id="f13_fail",
            strategy_id="strat_a",
            strategy_version="1.0",
        )
    # Must not recreate staging directory or raise FileNotFoundError.
    assert not (tmp_path / ".staging" / "f13_fail").exists()


def test_f16_ex_date_missing_raises_value_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import datetime, timezone

    provider = fixture_provider()
    instruments = provider.instrument_master()
    prices = provider.price_panel
    calendar = pd.DatetimeIndex(sorted(pd.to_datetime(prices["trade_date"]).unique()))[:5]
    prices = prices[pd.to_datetime(prices["trade_date"]).isin(calendar)].copy()
    config = AdmissionConfig(
        schema_version="admission_run_config/1.0",
        run_id="f16_test",
        mode="research",
        start=str(calendar[0].date()),
        end=str(calendar[-1].date()),
        as_of=datetime(2026, 1, 9, tzinfo=timezone.utc),
        output_root=tmp_path,
        allocations=(StrategyAllocation("s", "1.0", 1.0, "default"),),
        primary_scenario="base",
        scenarios=(
            ExecutionScenario(
                scenario_id="base", scenario_role="primary", execution_model="next_open"
            ),
        ),
        benchmark_id="cash",
        strict=True,
        decision_rule_set="etf_decision_rules/1.0",
        fail_closed=True,
    )
    runtime = RuntimeSpec(
        strategy_id="s",
        strategy_version="1.0",
        card_sha256="card",
        family="trend",
        role="core",
        allocation=1.0,
        profile_id="default",
        primary_execution_model="next_open",
        allowed_execution_models=frozenset({"next_open"}),
        max_portfolio_weight=1.0,
        max_single_etf_weight=1.0,
        max_sleeve_weight=1.0,
        max_underlying_weight=1.0,
        risk_budget_hash="rb",
        mode="research",
        signal_config={"rebalance": {"type": "daily"}},
        universe_config={},
    )

    scenario_mod = __import__(
        "etf_strategy_admission.admission.engine.scenario", fromlist=["_PreparedFrame"]
    )
    orig_pf = scenario_mod._PreparedFrame

    def broken_pf(*args: object, **kwargs: object) -> _PreparedFrame:
        if kwargs.get("kind") == "ex_date":
            kwargs = dict(kwargs)
            kwargs["ex_dates"] = None
        return orig_pf(*args, **kwargs)

    monkeypatch.setattr(scenario_mod, "_PreparedFrame", broken_pf)

    ca_frame = pd.DataFrame(
        [{"ex_date": "2026-01-05", "security_code": "510300.SH", "action_type": "cash_dividend"}]
    )
    with pytest.raises(ValueError, match="missing ex_dates"):
        _run_strategy_scenario(
            allocation=config.allocations[0],
            runtime=runtime,
            strategy=lambda req: pd.DataFrame(),
            provider=provider,
            instruments=instruments,
            prices=prices,
            data_frames={"corporate_actions": ca_frame},
            allowed_fields=None,
            calendar=calendar,
            snapshot_id="snap",
            config=config,
            scenario=config.scenarios[0],
            benchmark={"status": "PASS", "returns": pd.DataFrame()},
        )


def test_f17_report_write_is_atomic(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    report_path = tmp_path / "report.md"
    config = AdmissionConfig(
        schema_version="admission_run_config/1.0",
        run_id="f17_test",
        mode="research",
        start="2026-01-02",
        end="2026-01-09",
        as_of=datetime(2026, 1, 9, tzinfo=timezone.utc),
        output_root=tmp_path,
        allocations=(StrategyAllocation("s", "1.0", 1.0, "default"),),
        primary_scenario="base",
        scenarios=(
            ExecutionScenario(
                scenario_id="base", scenario_role="primary", execution_model="next_open"
            ),
        ),
        benchmark_id="cash",
        strict=True,
        decision_rule_set="etf_decision_rules/1.0",
        fail_closed=True,
    )
    _write_report(
        report_path,
        [
            {
                "strategy_id": "s",
                "strategy_version": "1.0",
                "engineering_status": "PASS",
                "admission_decision": "Hold",
                "review_note": "ok",
            }
        ],
        config,
    )
    assert report_path.exists()
    text = report_path.read_text(encoding="utf-8")
    assert "# ETF Admission Run `f17_test`" in text
    assert "| s | 1.0 | PASS | Hold | ok |" in text
    # No leftover temp files in directory.
    assert [p.name for p in tmp_path.iterdir()] == ["report.md"]


def test_fixture_registry_importable() -> None:
    assert callable(fixture_registry)
