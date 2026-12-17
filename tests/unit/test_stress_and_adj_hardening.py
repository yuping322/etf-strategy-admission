"""Unit tests for Batch 1 & 2 hardening:

clean QFQ adj_factor, return bounds, 50-ETF pool, stress CLI, and COMBO D.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from etf_strategy_admission.daily_paper import load_daily_config
from etf_strategy_admission.data.fetchers.base import resolve_catalog_entries
from etf_strategy_admission.data.fetchers.failover import (
    reconstruct_clean_adj_factor_from_qfq,
    validate_adjusted_return_bounds,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_stress_module():
    spec = importlib.util.spec_from_file_location(
        "run_stress_suite", REPO_ROOT / "scripts/run_stress_suite.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_reconstruct_clean_adj_factor_eliminates_additive_qfq_drift() -> None:
    """Synthetic split + dividend ETF under additive-QFQ must recover multiplicative adj_factor."""
    dates = pd.date_range("2020-01-02", periods=6, freq="B")
    # True underlying adjusted price grows +2% per day cleanly:
    # Day 0: raw=2.00, Day 1: raw=2.04 (+2%), Day 2: 1-for-2 split raw=1.0404 (adj=+2%),
    # Day 3: raw=1.061208 (+2%), Day 4: ex-div 0.10 -> 0.98243216, Day 5: 1.0020808 (+2%)
    raw_closes = [2.00, 2.04, 1.0404, 1.061208, 0.98243216, 1.0020808]
    # Tencent additive QFQ: qfq[t] = raw[t] / future_splits[t] - future_divs[t]
    qfq_closes = [
        2.00 / 2.0 - 0.10,
        2.04 / 2.0 - 0.10,
        1.0404 - 0.10,
        1.061208 - 0.10,
        0.98243216,
        1.0020808,
    ]
    raw_df = pd.DataFrame({"trade_date": dates, "security_code": "510880.SH", "close": raw_closes})
    qfq_df = pd.DataFrame({"trade_date": dates, "close": qfq_closes})

    out = reconstruct_clean_adj_factor_from_qfq(raw_df, qfq_df)
    adj_c = out["close"] * out["adj_factor"]
    rets = adj_c.pct_change().dropna().to_numpy()
    # Every daily adjusted return must be ~+2% (zero drift, exact split & dividend restoration)
    assert np.allclose(rets, 0.02, atol=0.005), f"unexpected adjusted returns: {rets}"
    assert validate_adjusted_return_bounds(out, max_abs_daily_ret=0.22) == []


def test_validate_adjusted_return_bounds_flags_unadjusted_split() -> None:
    dates = pd.date_range("2021-05-13", periods=3, freq="B")
    df = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "512690.SH",
            "close": [2.60, 1.30, 1.32],
            "adj_factor": [1.0, 1.0, 1.0],
        }
    )
    anomalies = validate_adjusted_return_bounds(df, max_abs_daily_ret=0.22)
    assert len(anomalies) == 1
    assert "512690.SH" in anomalies[0]


def test_stress_expanded_50etf_pool_resolves_against_catalog() -> None:
    entries, _plan, _catalog = resolve_catalog_entries(
        REPO_ROOT / "config/universe_memberships.yaml",
        REPO_ROOT / "config/instrument_catalog.yaml",
        ["stress_expanded_50etf_pool"],
    )
    assert len(entries) == 50
    for code in ("588000.SH", "511090.SH", "512690.SH", "513130.SH", "510880.SH"):
        assert code in entries


def test_stress_suite_combine_and_block_bootstrap() -> None:
    mod = _load_stress_module()
    rng = np.random.default_rng(7)
    dates = pd.date_range("2020-01-02", periods=500, freq="B")
    r1 = pd.Series(rng.normal(0.0003, 0.006, len(dates)), index=dates)
    r2 = pd.Series(rng.normal(0.00025, 0.005, len(dates)), index=dates)
    nav_map = {"s1": (1.0 + r1).cumprod(), "s2": (1.0 + r2).cumprod()}
    res = mod.combine_strategy_navs(nav_map, {"s1": 0.5, "s2": 0.5})
    assert res["full"]["n"] >= 490
    bs = res["bootstrap_1000"]
    assert bs["n_trials"] == 1000
    assert bs["mdd_p99"] <= bs["mdd_p95"] <= bs["mdd_p50"] <= 0.0


def test_combo_d_configs_load_and_weights_sum_to_one() -> None:
    cfg = load_daily_config(REPO_ROOT / "config/daily_paper_combo_f.yaml")
    assert cfg.book_id == "combo_f_all_weather_5_paper_v1"
    assert len(cfg.strategies) == 5
    assert abs(sum(s.allocation for s in cfg.strategies) - 1.0) < 1e-9

    pol = yaml.safe_load(
        (REPO_ROOT / "config/portfolio_policy_combo_f.yaml").read_text(encoding="utf-8")
    )
    assert pol["portfolio_id"] == "combo_f_all_weather_5_v1"
    assert abs(sum(float(x["weight"]) for x in pol["strategy_weights"]) - 1.0) < 1e-9
