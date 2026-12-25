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
            rows.append({"trade_date": d, "security_code": "511010.SH", "open": p_b, "close": p_b})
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


def test_same_avg_benchmark_not_diluted_by_pre_active_warmup_days() -> None:
    dates = pd.bdate_range("2018-01-02", periods=200)
    rows = []
    for i, d in enumerate(dates):
        p_eq = 1.0 * (1.002**i)
        p_mmf = 1.0 * (1.0001**i)
        rows.append({"trade_date": d, "security_code": "510300.SH", "open": p_eq, "close": p_eq})
        rows.append({"trade_date": d, "security_code": "511880.SH", "open": p_mmf, "close": p_mmf})
    prices = pd.DataFrame(rows)
    # Strategy only starts allocating on day 100 (100% in 510300.SH)
    w_df = pd.DataFrame(
        [
            {"date": d, "symbol": "510300.SH", "target_weight": 1.0, "cash_target_weight": 0.0}
            for d in dates[100:]
        ]
    )
    bench = build_same_avg_weight_static_benchmark(w_df, prices, cost_bps_per_side=0.0)
    # Benchmark must start at active date (len=100) and earn ~0.002/day (not diluted 50% by warmup)
    assert len(bench) == 100
    assert float(bench.iloc[5:].mean()) > 0.0018


def test_ex_top_k_stats_never_strips_losing_trades() -> None:
    from etf_strategy_admission.admission.redteam.metrics import compute_ex_top_k_stats
    from etf_strategy_admission.admission.redteam.models import TradeRecord

    dates = pd.bdate_range("2021-01-04", periods=30)
    daily_rets = pd.Series(-0.005, index=dates)
    contrib = pd.DataFrame({"510300.SH": -0.005}, index=dates)
    losing_trades = [
        TradeRecord("510300.SH", str(dates[0].date()), str(dates[14].date()), 15, 1.0, -0.075),
        TradeRecord("510300.SH", str(dates[15].date()), str(dates[29].date()), 15, 1.0, -0.075),
    ]
    stats = compute_ex_top_k_stats(daily_rets, losing_trades, contrib, top_k=2)
    assert stats["ex_top_k_ann_return"] < 0.0


def test_build_core_baseline_returns_steady2_and_growth1() -> None:
    from etf_strategy_admission.admission.redteam import build_core_baseline_returns

    dates = pd.bdate_range("2020-01-02", periods=60)
    rows = []
    for sym, drift in (("510300.SH", 0.001), ("511010.SH", 0.0002), ("518880.SH", 0.0004)):
        px = 1.0 * np.cumprod(1.0 + np.full(len(dates), drift))
        for d, c in zip(dates, px, strict=True):
            rows.append({"trade_date": d, "security_code": sym, "open": c, "close": c})
    baselines = build_core_baseline_returns(pd.DataFrame(rows), cost_bps_per_side=0.0)
    assert set(baselines.keys()) == {"STEADY_2", "GROWTH_1"}
    assert float(baselines["GROWTH_1"].sum()) > float(baselines["STEADY_2"].sum()) > 0.0


def test_passport_verify_rejects_failed_redteam_block(tmp_path: Path) -> None:
    from etf_strategy_admission.admission.passport import ETF_PASSPORT_SCHEMA, ETFStrategyPassport
    from etf_strategy_admission.admission.passport_verify import verify_etf_passport

    p_path = tmp_path / "demo.passport.json"
    passport = ETFStrategyPassport(
        schema_version=ETF_PASSPORT_SCHEMA,
        verdict="PASS",
        strategy_id="demo_strat",
        strategy_version="v1",
        profile_id="p1",
        experiment_family="demo",
        logic_sha256="a" * 64,
        weights_sha256="b" * 64,
        weights_path="weights/demo.parquet",
        data_snapshot_sha256="c" * 64,
        trial_count_ledger=1,
        trial_count_upstream=0,
        trial_count_used=1,
        orthogonality_scope="standalone_new_track",
        benchmark_mode="same_avg_weight_bh",
        recommended_weight_range=(0.15, 0.25),
        gate_summary={"redteam": {"final_status": "REJECT", "reasons": ["PARAM_CLIFF_DETECTED"]}},
        soft_warnings=(),
        reasons=(),
        issued_at="2026-01-01T00:00:00+00:00",
        expires_at="2099-01-01T00:00:00+00:00",
    )
    passport.save(p_path)
    res = verify_etf_passport(p_path, verify_logic=False, verify_weights=False)
    assert not res.valid
    assert any("REDTEAM_VERDICT_NOT_PASS" in e for e in res.errors)


def test_redteam_threshold_comparators_fail_closed_on_non_finite() -> None:
    from etf_strategy_admission.admission.redteam.gates_rt import _breaches_max, _breaches_min

    for bad in (float("nan"), float("inf"), float("-inf")):
        assert _breaches_min(bad, -999.0) is True
        assert _breaches_max(bad, 999.0) is True
    assert _breaches_min(0.10, 0.05) is False
    assert _breaches_min(0.04, 0.05) is True
    assert _breaches_max(0.10, 0.20) is False
    assert _breaches_max(0.25, 0.20) is True


def test_redteam_policy_rejects_invalid_static_bench_mode(tmp_path: Path) -> None:
    base_text = (REPO_ROOT / "config" / "redteam_policy.yaml").read_text(encoding="utf-8")
    bad_policy = tmp_path / "bad_redteam_policy.yaml"
    bad_policy.write_text(
        base_text.replace("same_avg_weight_monthly_rebalance", "typo_invalid_mode"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unsupported rt1_pool_bias.static_benchmark.mode"):
        load_redteam_policy(bad_policy)
