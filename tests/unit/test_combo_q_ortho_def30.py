"""Unit tests for COMBO Q (ORTHO_5_DEF30) portfolio policy and daily paper config."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.daily_paper import load_daily_config
from etf_strategy_admission.portfolio.aggregator import load_portfolio_policy
from etf_strategy_admission.registry import discover_installed_strategy_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.requires_strategy_lab
def test_combo_q_config_policy_and_profiles_valid() -> None:
    """COMBO Q (ORTHO_5_DEF30) must load cleanly, sum to 1.0, and resolve all 5 profiles."""
    policy = load_portfolio_policy(REPO_ROOT / "config/portfolio_policy_combo_q.yaml")
    cfg = load_daily_config(REPO_ROOT / "config/daily_paper_combo_q.yaml")

    assert policy.portfolio_id == "combo_q_ortho_def30_5_v1"
    assert cfg.book_id == "combo_q_ortho_def30_5_paper_v1"
    assert policy.risk_limits.exempt_defensive_from_concentration_caps is True
    assert abs(sum(s.weight for s in policy.strategy_weights) - 1.0) < 1e-9
    assert abs(sum(s.allocation for s in cfg.strategies) - 1.0) < 1e-9

    policy_map = {(s.strategy_id, s.version): float(s.weight) for s in policy.strategy_weights}
    paper_map = {(s.strategy_id, s.version): float(s.allocation) for s in cfg.strategies}
    assert policy_map == paper_map

    expected_profiles = {
        "etf_zero_eq_defensive_parity": ("zero_eq_def_5etf_v2", 0.300),
        "etf_all_weather_trend": ("aw_trend_6etf_v41", 0.175),
        "etf_epo_lowcorr": ("epo_250d_pure", 0.175),
        "etf_contrarian_fear_greed": ("fear_greed_daily_v1", 0.175),
        "etf_global_offensive_trend": ("global_off_4etf_ma200_v2", 0.175),
    }
    assert len(cfg.strategies) == len(expected_profiles)

    registry = discover_installed_strategy_registry(pd.DataFrame())
    for s in cfg.strategies:
        assert s.enabled and s.required
        exp_prof, exp_alloc = expected_profiles[s.strategy_id]
        assert s.profile_id == exp_prof
        assert abs(float(s.allocation) - exp_alloc) < 1e-9
        entry = registry.resolve(s.strategy_id, s.version)
        assert s.profile_id in (entry.profile_paths or {})
