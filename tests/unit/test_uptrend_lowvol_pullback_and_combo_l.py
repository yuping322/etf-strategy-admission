"""Combo D policy, registry wiring, and daily paper config tests."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.daily_paper import load_daily_config
from etf_strategy_admission.portfolio.aggregator import load_portfolio_policy
from etf_strategy_admission.registry import discover_installed_strategy_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


def _u_row(code: str, sleeve: str, idx_id: str, clone_id: str) -> dict[str, object]:
    return {
        "security_code": code,
        "sleeve": sleeve,
        "tracking_index_id": idx_id,
        "clone_group_id": clone_id,
        "listing_date": "2010-01-01",
    }


@pytest.mark.requires_strategy_lab
def test_combo_d_policy_and_registry_wiring() -> None:
    policy_path = REPO_ROOT / "config" / "portfolio_policy_combo_l.yaml"
    policy = load_portfolio_policy(policy_path)
    assert policy.portfolio_id == "combo_l_all_weather_alpha_v1"
    assert abs(sum(w.weight for w in policy.strategy_weights) - 1.0) < 1e-9

    master = pd.DataFrame(
        [
            _u_row("510300.SH", "broad_style", "IDX_300", "CG_300"),
            _u_row("511010.SH", "defensive", "IDX_CGB5", "CG_CGB5"),
        ]
    )
    registry = discover_installed_strategy_registry(master)
    registered_ids = {(item.strategy_id, item.version) for item in registry.list()}
    for sw in policy.strategy_weights:
        assert (sw.strategy_id, sw.version) in registered_ids


@pytest.mark.requires_strategy_lab
def test_daily_paper_combo_d_config_loads_and_matches_profiles() -> None:
    cfg = load_daily_config(REPO_ROOT / "config" / "daily_paper_combo_l.yaml")
    assert cfg.book_id == "combo_l_all_weather_alpha_paper_v1"
    assert abs(sum(s.allocation for s in cfg.strategies) - 1.0) < 1e-9
    registry = discover_installed_strategy_registry(pd.DataFrame())
    for s in cfg.strategies:
        item = registry.resolve(s.strategy_id, s.version)
        assert s.profile_id in (item.profile_paths or {}), (
            f"missing profile {s.profile_id} for {s.strategy_id}"
        )
