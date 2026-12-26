"""Unit tests for offensive_sleeve_crash_vol_cap overlay and COMBO R config."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.daily_paper import load_daily_config
from etf_strategy_admission.portfolio.aggregator import PortfolioAllocator, load_portfolio_policy
from etf_strategy_admission.portfolio.enhancements import compute_offensive_sleeve_crash_vol_scale
from etf_strategy_admission.registry import discover_installed_strategy_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.requires_strategy_lab
def test_combo_r_config_policy_and_profiles_valid() -> None:
    """COMBO R must load cleanly, enable W30_T90_M30 overlay, and resolve all 5 profiles."""
    policy = load_portfolio_policy(REPO_ROOT / "config/portfolio_policy_combo_r.yaml")
    cfg = load_daily_config(REPO_ROOT / "config/daily_paper_combo_r.yaml")

    assert policy.portfolio_id == "combo_r_ortho_def30_vcap_5_v1"
    assert cfg.book_id == "combo_r_ortho_def30_vcap_5_paper_v1"
    assert policy.risk_limits.exempt_defensive_from_concentration_caps is True
    assert abs(sum(s.weight for s in policy.strategy_weights) - 1.0) < 1e-9
    assert abs(sum(s.allocation for s in cfg.strategies) - 1.0) < 1e-9

    cap_cfg = policy.offensive_sleeve_crash_vol_cap
    assert cap_cfg["enabled"] is True
    assert cap_cfg["exempt_strategy_ids"] == ["etf_zero_eq_defensive_parity"]
    assert cap_cfg["target_vol"] == 0.09
    assert cap_cfg["vol_lookback"] == 30
    assert cap_cfg["ma_lookback"] == 30
    assert cap_cfg["short_return_lookback"] == 10
    assert cap_cfg["min_scale"] == 0.20

    registry = discover_installed_strategy_registry(pd.DataFrame())
    for s in cfg.strategies:
        assert s.enabled and s.required
        entry = registry.resolve(s.strategy_id, s.version)
        assert s.profile_id in (entry.profile_paths or {})


def test_crash_vol_cap_zero_intrusion_on_combo_q() -> None:
    """COMBO Q without offensive_sleeve_crash_vol_cap must remain completely unaffected."""
    policy_q = load_portfolio_policy(REPO_ROOT / "config/portfolio_policy_combo_q.yaml")
    assert policy_q.offensive_sleeve_crash_vol_cap == {}

    dates = pd.bdate_range("2025-01-01", periods=40)
    crash_rets = pd.DataFrame(
        {
            (s.strategy_id, s.version): np.where(np.arange(40) % 2 == 0, -0.025, 0.005)
            for s in policy_q.strategy_weights
        },
        index=dates,
    )
    targets = {
        ("etf_zero_eq_defensive_parity", "v1"): {"511010.SH": 1.0},
        ("etf_all_weather_trend", "v1"): {"510300.SH": 1.0},
        ("etf_epo_lowcorr", "v1"): {"510500.SH": 1.0},
        ("etf_contrarian_fear_greed", "v1"): {"159915.SZ": 1.0},
        ("etf_global_offensive_trend", "v1"): {"513100.SH": 1.0},
    }
    agg_q = PortfolioAllocator(policy_q).aggregate(targets, strategy_returns_pit=crash_rets)
    assert math.isclose(agg_q.target_weights["511010.SH"], 0.300, rel_tol=1e-9)
    assert math.isclose(agg_q.target_weights["510300.SH"], 0.175, rel_tol=1e-9)
    assert math.isclose(agg_q.cash_weight, 0.0, abs_tol=1e-9)


def test_crash_vol_cap_ignores_bull_surge_and_trims_only_offensive_in_crash() -> None:
    """High-vol bull surge stays 1.0; high-vol crash trims only offensive sleeve, not anchor."""
    policy_r = load_portfolio_policy(REPO_ROOT / "config/portfolio_policy_combo_r.yaml")
    allocator = PortfolioAllocator(policy_r)
    dates = pd.bdate_range("2025-01-01", periods=40)

    targets = {
        ("etf_zero_eq_defensive_parity", "v1"): {"511010.SH": 1.0},
        ("etf_all_weather_trend", "v1"): {"510300.SH": 1.0},
        ("etf_epo_lowcorr", "v1"): {"510500.SH": 1.0},
        ("etf_contrarian_fear_greed", "v1"): {"159915.SZ": 1.0},
        ("etf_global_offensive_trend", "v1"): {"513100.SH": 1.0},
    }

    # Case 1: High-vol upside bull surge -> eq > MA30 and 10D ret > 0 -> zero de-risking
    bull_pattern = np.where(np.arange(40) % 2 == 0, 0.022, -0.004)
    bull_rets = pd.DataFrame(
        {(s.strategy_id, s.version): bull_pattern for s in policy_r.strategy_weights},
        index=dates,
    )
    agg_bull = allocator.aggregate(targets, strategy_returns_pit=bull_rets)
    assert math.isclose(agg_bull.target_weights["511010.SH"], 0.300, rel_tol=1e-9)
    assert math.isclose(agg_bull.target_weights["510300.SH"], 0.175, rel_tol=1e-9)
    assert math.isclose(agg_bull.cash_weight, 0.0, abs_tol=1e-9)

    # Case 2: High-vol crash -> offensive sleeve scaled down, 30% defensive anchor untouched
    crash_pattern = np.where(np.arange(40) % 2 == 0, -0.025, 0.005)
    crash_rets = pd.DataFrame(
        {(s.strategy_id, s.version): crash_pattern for s in policy_r.strategy_weights},
        index=dates,
    )
    expected_scale = compute_offensive_sleeve_crash_vol_scale(
        pd.Series(crash_pattern, index=dates),
        target_vol=0.09,
        vol_lookback=30,
        ma_lookback=30,
        short_return_lookback=10,
        min_scale=0.20,
        min_history=15,
    )
    assert 0.20 <= expected_scale < 0.60

    agg_crash = allocator.aggregate(targets, strategy_returns_pit=crash_rets)
    assert math.isclose(agg_crash.target_weights["511010.SH"], 0.300, rel_tol=1e-9)
    for code in ("510300.SH", "510500.SH", "159915.SZ", "513100.SH"):
        assert math.isclose(agg_crash.target_weights[code], 0.175 * expected_scale, rel_tol=1e-9)
    assert math.isclose(agg_crash.cash_weight, 0.70 * (1.0 - expected_scale), abs_tol=1e-9)

    # Case 3: Insufficient history (< min_history=15) -> fail-safe scale 1.0
    short_scale = compute_offensive_sleeve_crash_vol_scale(
        pd.Series(crash_pattern[:10], index=dates[:10]),
        min_history=15,
    )
    assert short_scale == 1.0


def test_crash_vol_cap_fail_safe_on_nan_min_scale_and_bool_params() -> None:
    import math

    dates = pd.bdate_range("2024-01-02", periods=40)
    # Sharp downtrend with high vol to trigger crash regime
    rets = pd.Series([-0.03 if i % 2 == 0 else 0.01 for i in range(40)], index=dates)
    scale_nan = compute_offensive_sleeve_crash_vol_scale(rets, min_scale=float("nan"))
    assert math.isfinite(scale_nan) and scale_nan == 1.0
    scale_inf = compute_offensive_sleeve_crash_vol_scale(rets, min_scale=float("inf"))
    assert math.isfinite(scale_inf) and scale_inf == 1.0

    # Bool / invalid string params in policy must fall back safely without raising or NaN weights.
    from dataclasses import replace

    base_policy = load_portfolio_policy(REPO_ROOT / "config/portfolio_policy_combo_r.yaml")
    bad_cap_cfg = {
        **base_policy.offensive_sleeve_crash_vol_cap,
        "target_vol": True,
        "vol_lookback": "not_a_number",
        "ma_lookback": False,
        "min_scale": float("nan"),
        "min_history": "bad",
    }
    bad_policy = replace(base_policy, offensive_sleeve_crash_vol_cap=bad_cap_cfg)
    targets = {
        ("etf_zero_eq_defensive_parity", "v1"): {"511010.SH": 1.0},
        ("etf_all_weather_trend", "v1"): {"510300.SH": 1.0},
        ("etf_epo_lowcorr", "v1"): {"510500.SH": 1.0},
        ("etf_contrarian_fear_greed", "v1"): {"159915.SZ": 1.0},
        ("etf_global_offensive_trend", "v1"): {"513100.SH": 1.0},
    }
    crash_rets = pd.DataFrame(
        {(s.strategy_id, s.version): rets for s in bad_policy.strategy_weights},
        index=dates,
    )
    agg = PortfolioAllocator(bad_policy).aggregate(targets, strategy_returns_pit=crash_rets)
    assert all(math.isfinite(v) for v in agg.target_weights.values())
    assert math.isfinite(agg.cash_weight)
