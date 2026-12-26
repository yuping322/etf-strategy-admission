"""Unit tests for multi-strategy plugin discovery, dotted package identity, and CLI flags."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from unittest.mock import patch

from etf_strategy_admission.cli import build_parser
from etf_strategy_admission.dependency.registry_lock import _package_identity
from etf_strategy_admission.registry import _installed_bundle_root, discover_strategy_registry
from etf_strategy_admission.runner_support import fixture_provider


class _FakeEntryPoint:
    def __init__(self, name: str, module: str, value: str) -> None:
        self.name = name
        self.module = module
        self.value = value
        self.dist = None


def test_installed_bundle_root_resolves_multi_strategy_package(tmp_path: Path) -> None:
    strat_dir = tmp_path / "fake_lab_pkg" / "strategies" / "strat_alpha"
    strat_dir.mkdir(parents=True)
    card_path = strat_dir / "strategy.yaml"
    card_path.write_text("strategy_id: strat_alpha\n", encoding="utf-8")
    mod_file = strat_dir / "strat_alpha.py"
    mod_file.write_text("def generate_intent(req): return req\n", encoding="utf-8")

    fake_mod = types.ModuleType("fake_lab_pkg.strategies.strat_alpha.strat_alpha")
    fake_mod.__file__ = str(mod_file)
    ep = _FakeEntryPoint(
        name="strat_alpha_v1",
        module="fake_lab_pkg.strategies.strat_alpha.strat_alpha",
        value="fake_lab_pkg.strategies.strat_alpha.strat_alpha:generate_intent",
    )
    with patch.object(importlib, "import_module", return_value=fake_mod):
        resolved = _installed_bundle_root(ep)
    assert resolved == strat_dir.resolve()


def test_package_identity_resolves_dotted_top_level_package(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with (
        patch(
            "etf_strategy_admission.dependency.registry_lock.importlib.metadata.packages_distributions",
            return_value={"etf_strategy_lab": ["etf-strategy-lab"]},
        ),
        patch(
            "etf_strategy_admission.dependency.registry_lock.importlib.metadata.version",
            return_value="1.2.3",
        ),
    ):
        name, version = _package_identity(
            bundle,
            "etf_strategy_lab.strategies.etf_alpha.etf_alpha:generate_intent",
        )
    assert name == "etf-strategy-lab"
    assert version == "1.2.3"


def test_package_identity_falls_back_to_entry_point_dist(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()

    class _FakeDist:
        name = "etf-strategy-lab"
        version = "1.0.0"
        metadata = {"Name": "etf-strategy-lab"}

    class _FakeEP:
        module = "etf_strategy_lab.strategies.etf_alpha.etf_alpha"
        value = "etf_strategy_lab.strategies.etf_alpha.etf_alpha:generate_intent"
        dist = _FakeDist()

    class _FakeEPS:
        def select(self, group: str) -> list[_FakeEP]:
            return [_FakeEP()] if group == "etf_strategy_admission.intent_builders" else []

    with (
        patch(
            "etf_strategy_admission.dependency.registry_lock.importlib.metadata.packages_distributions",
            return_value={},
        ),
        patch(
            "etf_strategy_admission.dependency.registry_lock.importlib.metadata.entry_points",
            return_value=_FakeEPS(),
        ),
    ):
        name, version = _package_identity(
            bundle,
            "etf_strategy_lab.strategies.etf_alpha.etf_alpha:generate_intent",
        )
    assert name == "etf-strategy-lab"
    assert version == "1.0.0"


def test_discover_strategy_registry_accepts_explicit_strategy_root(tmp_path: Path) -> None:
    strat_root = tmp_path / "custom_strats"
    bundle = strat_root / "my_dummy"
    (bundle / "profiles").mkdir(parents=True)
    (bundle / "my_dummy.py").write_text(
        "def generate_intent(request):\n    return None\n",
        encoding="utf-8",
    )
    (bundle / "strategy.yaml").write_text(
        "schema_version: etf_strategy_card/1.0\n"
        "strategy_id: my_dummy\n"
        "version: v1\n"
        "display_name: Dummy\n"
        "status: registered\n"
        "family: momentum\n"
        "hypothesis: {economic_logic: x, expected_edge: y, falsification: z}\n"
        "universe: {sleeves: [broad_style], universe_policy: liquid_etf_v1, "
        "min_listing_days: 0, min_adv_20d_cny: 0, clone_policy: best_liquidity_tracking_cost}\n"
        "signal_definition: {implementation: dummy_v1}\n"
        "execution: {decision_time: T_close, effective_from: T_plus_1_open, "
        "primary_model: next_open, alternatives: [], max_participation: 0.02, "
        "min_trade_notional_cny: 10000, allow_renormalize_after_reject: false}\n"
        "data: {sources: [{logical_name: etf_market_daily, known_at: T_close}], "
        "point_in_time_risks: []}\n"
        "evidence: {external_project: t, external_code_revision: t, source_evidence_id: t, "
        "equivalence_status: pending, experiment_family: t, final_experiment_id: t, "
        "trial_census_status: missing, research_period: [2020-01-01, 2021-01-01], "
        "validation_period: [2021-01-02, 2021-06-01], lockbox_period: [2021-06-02, 2022-01-01]}\n"
        "expected_defects: [dummy_defect]\n"
        "risk_budget: {max_portfolio_weight: 1.0, max_single_etf_weight: 1.0, "
        "max_sleeve_weight: 1.0, max_underlying_index_weight: 1.0, max_monthly_turnover: 1.0}\n"
        "admission: {requested_role: Core, minimum_decision: Watch, hard_blocks: []}\n"
        "ownership: {owner: test, created_at: 2026-01-01T00:00:00+08:00, "
        "strategy_entrypoint: my_dummy:generate_intent}\n",
        encoding="utf-8",
    )
    registry = discover_strategy_registry(
        tmp_path / "empty_project",
        fixture_provider().instrument_master(),
        strategy_root=strat_root,
    )
    item = registry.resolve("my_dummy", "v1")
    assert item.strategy_id == "my_dummy"
    assert item.bundle_root == bundle.resolve()
    # Ensure no sys.modules leak of bare module name
    assert "my_dummy" not in sys.modules


def test_cli_parsers_accept_plugin_and_override_flags() -> None:
    parser = build_parser()

    admit_args = parser.parse_args(
        [
            "admit-check",
            "--strategy",
            "s1",
            "--profile",
            "p1",
            "--installed-registry",
            "--strategy-root",
            "/tmp/strats",
            "--fixture",
        ]
    )
    assert admit_args.installed_registry is True
    assert admit_args.strategy_root == Path("/tmp/strats")

    pver_args = parser.parse_args(
        [
            "passport-verify",
            "--passport",
            "/tmp/p.json",
            "--installed-registry",
            "--strategy-root",
            "/tmp/strats",
        ]
    )
    assert pver_args.installed_registry is True
    assert pver_args.strategy_root == Path("/tmp/strats")

    bt_args = parser.parse_args(
        [
            "portfolio-backtest",
            "--portfolio-policy",
            "/tmp/policy.yaml",
            "--parquet-root",
            "/tmp/pq",
            "--output-root",
            "/tmp/out",
            "--run-id",
            "r1",
            "--strategy-root",
            "/tmp/strats",
            "--universe-config",
            "/tmp/uni.yaml",
        ]
    )
    assert bt_args.strategy_root == Path("/tmp/strats")
    assert bt_args.universe_config == Path("/tmp/uni.yaml")
