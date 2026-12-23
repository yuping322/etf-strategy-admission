"""Unit tests for the L1 red-team 5-step audit engine and policy schema."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.admission.redteam import (
    REDTEAM_POLICY_SCHEMA,
    ParamSpec,
    block_bootstrap_mdd,
    build_same_avg_weight_static_benchmark,
    build_static_equal_weight_benchmark,
    extract_roundtrip_trades,
    load_macro_bucket_map,
    load_redteam_policy,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_load_redteam_policy_contract() -> None:
    policy_path = REPO_ROOT / "config" / "redteam_policy.yaml"
    pol = load_redteam_policy(policy_path)
    assert pol.schema_version == REDTEAM_POLICY_SCHEMA
    assert pol.strict_fail_closed is True
    assert "513100.SH" in pol.substitutions
    assert "518880.SH" in pol.substitutions
    assert "511010.SH" in pol.substitutions
    assert pol.perturbation_factors == (0.5, 0.8, 1.2, 1.5)
    assert pol.high_friction_bps_per_side == 20.0
    assert pol.bootstrap_iterations == 1000
    assert pol.bootstrap_block_days == 20
    assert pol.core_baselines == ("STEADY_2", "GROWTH_1")
    assert pol.weight_grid == (0.15, 0.20, 0.25)


def test_load_redteam_policy_rejects_bad_schema(tmp_path: Path) -> None:
    bad = tmp_path / "bad_policy.yaml"
    bad.write_text("schema_version: unknown/0.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported redteam policy"):
        load_redteam_policy(bad)


def test_param_spec_perturbation_clamping() -> None:
    spec = ParamSpec(name="lookback", default=20, min_val=5, max_val=25, kind="int")
    assert spec.perturb(0.5) == 10
    assert spec.perturb(0.8) == 16
    assert spec.perturb(1.2) == 24
    assert spec.perturb(1.5) == 25  # clamped to max_val


def test_block_bootstrap_mdd_deterministic_and_monotone() -> None:
    rng = np.random.default_rng(42)
    rets = pd.Series(rng.normal(0.0003, 0.01, size=500))
    b1 = block_bootstrap_mdd(rets, iterations=500, block_days=20, seed=123, quantiles=(0.95, 0.99))
    b2 = block_bootstrap_mdd(rets, iterations=500, block_days=20, seed=123, quantiles=(0.95, 0.99))
    assert b1 == b2
    assert 0.0 < b1[0.95] <= b1[0.99] < 1.0


def test_static_equal_weight_benchmark_and_trade_extraction() -> None:
    dates = pd.bdate_range("2020-01-02", periods=120)
    rows = []
    for sym, drift in (("510300.SH", 0.0005), ("511010.SH", 0.0001)):
        px = 1.0 * np.cumprod(1.0 + np.full(len(dates), drift))
        for d, c in zip(dates, px, strict=True):
            rows.append({"trade_date": d, "security_code": sym, "open": c, "close": c})
    prices = pd.DataFrame(rows)

    bench = build_static_equal_weight_benchmark(prices, cost_bps_per_side=5.0)
    assert len(bench) == len(dates)
    assert float(bench.sum()) > 0.0

    # Two distinct holding intervals on 510300.SH
    w_rows = []
    for i, d in enumerate(dates):
        w = 0.8 if (10 <= i < 30 or 60 <= i < 90) else 0.0
        w_rows.append({"date": d, "symbol": "510300.SH", "weight": w})
    trades, contrib = extract_roundtrip_trades(pd.DataFrame(w_rows), prices)
    assert len(trades) == 2
    assert all(t.pnl_contrib > 0.0 for t in trades)
    assert not contrib.empty


def test_macro_bucket_map_loads_real_config() -> None:
    bmap = load_macro_bucket_map(REPO_ROOT / "config" / "instrument_macro_buckets.yaml")
    assert bmap["511010.SH"] == "CN_LONG_BOND"
    assert bmap["518880.SH"] == "GOLD"
    assert bmap["513100.SH"] == "US_CROSS_BORDER"


def test_no_futurewarning_on_prelisting_nans_and_same_avg_benchmark() -> None:
    dates = pd.bdate_range("2020-01-02", periods=90)
    rows = []
    # Asset A exists full window; Asset B starts halfway (creates leading NaNs in pivot)
    for i, d in enumerate(dates):
        p_a = 1.0 + i * 0.002
        rows.append({"trade_date": d, "security_code": "510300.SH", "open": p_a, "close": p_a})
        if i >= 40:
            p_b = 1.0 + i * 0.0005
            rows.append(
                {"trade_date": d, "security_code": "511010.SH", "open": p_b, "close": p_b}
            )
    prices = pd.DataFrame(rows)
    w_df = pd.DataFrame(
        [
            {"date": d, "symbol": "510300.SH", "target_weight": 0.2, "cash_target_weight": 0.8}
            for d in dates
        ]
    )
    eq_b = build_static_equal_weight_benchmark(prices, cost_bps_per_side=5.0)
    same_b = build_same_avg_weight_static_benchmark(w_df, prices, cost_bps_per_side=5.0)
    assert len(eq_b) == len(dates)
    assert len(same_b) == len(dates)
    assert float(same_b.sum()) > 0.0


def test_same_avg_benchmark_credits_511880_cash_return() -> None:
    dates = pd.bdate_range("2020-01-02", periods=60)
    rows = []
    for i, d in enumerate(dates):
        p_eq = 1.0 * (1.0005**i)
        p_mmf = 1.0 * (1.0002**i)
        rows.append({"trade_date": d, "security_code": "510300.SH", "open": p_eq, "close": p_eq})
        rows.append({"trade_date": d, "security_code": "511880.SH", "open": p_mmf, "close": p_mmf})
    prices = pd.DataFrame(rows)
    # 20% equity + 80% unallocated cash
    w_df = pd.DataFrame(
        [
            {"date": d, "symbol": "510300.SH", "target_weight": 0.20, "cash_target_weight": 0.80}
            for d in dates
        ]
    )
    b_with_mmf = build_same_avg_weight_static_benchmark(
        w_df, prices, cost_bps_per_side=0.0, cash_symbol="511880.SH"
    )
    b_zero_cash = build_same_avg_weight_static_benchmark(
        w_df, prices, cost_bps_per_side=0.0, cash_symbol="NON_EXISTENT"
    )
    assert float(b_with_mmf.sum()) > float(b_zero_cash.sum()) + 0.005
