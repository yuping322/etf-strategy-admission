"""Combo G (zero_eq_all_weather_4) config, universe, workflow, and integrity tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

from etf_strategy_admission.daily_paper import load_daily_config

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_combo_e_configs_universe_workflow_and_release_integrity() -> None:
    # 1. Daily paper config & portfolio policy
    cfg = load_daily_config(REPO_ROOT / "config/daily_paper_combo_g.yaml")
    assert cfg.book_id == "combo_g_zero_eq_all_weather_4_paper_v1"
    assert abs(sum(s.allocation for s in cfg.strategies) - 1.0) < 1e-9
    strategy_ids = [s.strategy_id for s in cfg.strategies]
    assert "etf_zero_eq_defensive_parity" in strategy_ids

    pol = yaml.safe_load(
        (REPO_ROOT / "config/portfolio_policy_combo_g.yaml").read_text(encoding="utf-8")
    )
    assert pol["portfolio_id"] == "combo_g_zero_eq_all_weather_4_v1"
    assert abs(sum(float(item["weight"]) for item in pol["strategy_weights"]) - 1.0) < 1e-9

    # 2. Universe membership registration
    uni = yaml.safe_load(
        (REPO_ROOT / "config/universe_memberships.yaml").read_text(encoding="utf-8")
    )
    assert "zero_eq_defensive_pool" in uni["universes"]
    assert set(uni["universes"]["zero_eq_defensive_pool"]["tradable_codes"]) == {
        "511010.SH",
        "511260.SH",
        "518880.SH",
        "159985.SZ",
        "159980.SZ",
    }

    # 3. Workflow staggered cron & isolated state branch
    wf_e = yaml.safe_load(
        (
            REPO_ROOT / ".github/workflows/paper-combo-g-zero-eq-all-weather-4.yml"
        ).read_text(encoding="utf-8")
    )
    wf_d = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/paper-combo-f-all-weather-5.yml").read_text(
            encoding="utf-8"
        )
    )
    on_e = wf_e.get("on", wf_e.get(True))
    on_d = wf_d.get("on", wf_d.get(True))
    cron_e = on_e["schedule"][0]["cron"]
    cron_d = on_d["schedule"][0]["cron"]
    assert cron_e != cron_d
    assert wf_e["env"]["STATE_BRANCH"] == "paper-state/combo-g-zero-eq-all-weather-4"
    assert wf_e["env"]["CONFIG_REL"] == "config/daily_paper_combo_g.yaml"

    # 4. Registered in release_integrity.py
    ri_path = REPO_ROOT / "tools/release_integrity.py"
    spec = importlib.util.spec_from_file_location("release_integrity", ri_path)
    assert spec is not None and spec.loader is not None
    ri_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ri_mod)
    cfg_names = [row[0] for row in ri_mod.CONFIG_SCHEMA_SPECS]
    assert "portfolio_policy_combo_g.yaml" in cfg_names
