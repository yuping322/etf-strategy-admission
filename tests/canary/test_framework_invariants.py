"""Canary framework self-test suite: 8 poison strategies + 1 healthy orthogonal positive control.

Any poison strategy escaping with PASS (or failing on the wrong gate/reason code) signals a
framework vulnerability in backtest execution, data alignment, or admission gates.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.admission.hashing import CASH_SENTINEL_SYMBOL
from etf_strategy_admission.admission.redteam import (
    ParamSpec,
    load_macro_bucket_map,
    load_redteam_policy,
    run_redteam_audit,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = REPO_ROOT / "config" / "redteam_policy.yaml"
MACRO_BUCKETS_PATH = REPO_ROOT / "config" / "instrument_macro_buckets.yaml"


def _build_synthetic_market() -> tuple[
    pd.DataFrame,
    pd.DataFrame,
    dict[str, pd.Series],
    pd.Series,
]:
    """Deterministic 2015-2022 synthetic ETF universe covering 2015/2018/2020 crisis windows."""
    dates = pd.bdate_range("2015-01-05", "2022-12-30")
    n = len(dates)
    rng = np.random.default_rng(20261222)

    crisis_mask = (
        ((dates >= "2015-06-12") & (dates <= "2016-01-29"))
        | ((dates >= "2018-01-26") & (dates <= "2018-12-28"))
        | ((dates >= "2020-01-20") & (dates <= "2020-03-31"))
    )
    crisis_arr = np.asarray(crisis_mask, dtype=bool)

    # Domestic equity factor: negative during crisis windows, mildly positive otherwise
    mkt_ret = rng.normal(0.00035, 0.011, size=n)
    mkt_ret[crisis_arr] = rng.normal(-0.0028, 0.016, size=int(crisis_arr.sum()))
    market_series = pd.Series(mkt_ret, index=dates, name="CSI300")

    # Secular-winner assets (513100, 518880, 511010) & mediocre domestic substitutes
    r_510300 = mkt_ret.copy()
    r_510500 = 0.9 * mkt_ret + rng.normal(0.0, 0.005, size=n)
    r_510880 = 0.7 * mkt_ret + rng.normal(0.0001, 0.004, size=n)
    r_513100 = 0.35 * mkt_ret + rng.normal(0.00065, 0.009, size=n)
    r_518880 = -0.10 * mkt_ret + rng.normal(0.00030, 0.006, size=n)
    r_511010 = -0.05 * mkt_ret + rng.normal(0.00018, 0.0018, size=n)
    r_511880 = np.full(n, 0.00008, dtype=np.float64)

    # Two orthogonal regime assets with clean persistent 60-day alternating trends + crisis hedge
    t_idx = np.arange(n, dtype=np.float64)
    phase = np.sin(2.0 * np.pi * t_idx / 120.0)
    r_alpha_a = (
        0.0014 * (phase > 0).astype(float)
        - 0.0006 * (phase <= 0).astype(float)
        - 0.25 * mkt_ret
        + rng.normal(0.0, 0.0035, size=n)
    )
    r_alpha_b = (
        0.0014 * (phase <= 0).astype(float)
        - 0.0006 * (phase > 0).astype(float)
        - 0.25 * mkt_ret
        + rng.normal(0.0, 0.0035, size=n)
    )

    series_map: dict[str, tuple[np.ndarray, str]] = {
        "510300.SH": (r_510300, "2012-05-28"),
        "510500.SH": (r_510500, "2013-03-15"),
        "510880.SH": (r_510880, "2007-01-18"),
        "513100.SH": (r_513100, "2013-05-15"),
        "518880.SH": (r_518880, "2013-07-29"),
        "511010.SH": (r_511010, "2013-03-25"),
        "511880.SH": (r_511880, "2013-04-09"),
        "519001.SH": (r_alpha_a, "2012-01-05"),
        "519002.SH": (r_alpha_b, "2012-01-05"),
        "515999.SH": (0.8 * mkt_ret + rng.normal(0.0005, 0.008, size=n), "2021-06-01"),
    }

    price_rows = []
    inst_rows = []
    for sym, (rets, list_date) in series_map.items():
        inst_rows.append({"security_code": sym, "listing_date": list_date})
        ld_ts = pd.Timestamp(list_date)
        valid_mask = dates >= ld_ts
        valid_dates = dates[valid_mask]
        valid_rets = rets[valid_mask]
        px = 1.0 * np.cumprod(1.0 + valid_rets)
        for d, c in zip(valid_dates, px, strict=True):
            price_rows.append(
                {"trade_date": d, "security_code": sym, "open": float(c), "close": float(c)}
            )

    prices_df = pd.DataFrame(price_rows)
    instruments_df = pd.DataFrame(inst_rows)

    # Core baselines: STEADY_2 (low-vol equity+bond+gold) and GROWTH_1 (higher equity beta)
    steady_2 = pd.Series(
        0.30 * r_510300 + 0.55 * r_511010 + 0.15 * r_518880,
        index=dates,
        name="STEADY_2",
    )
    growth_1 = pd.Series(
        0.65 * r_510300 + 0.25 * r_511010 + 0.10 * r_518880,
        index=dates,
        name="GROWTH_1",
    )
    baselines = {"STEADY_2": steady_2, "GROWTH_1": growth_1}
    return prices_df, instruments_df, baselines, market_series


def _healthy_orthogonal_weights(
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    params: Mapping[str, int | float],
) -> pd.DataFrame:
    """Smooth low-turnover trend follower on orthogonal assets (post-60d warmup)."""
    lb = int(params.get("lookback", 20))
    px = prices[prices["security_code"].isin(["519001.SH", "519002.SH"])].copy()
    px["trade_date"] = pd.to_datetime(px["trade_date"]).dt.normalize()
    close = px.pivot(index="trade_date", columns="security_code", values="close").sort_index()
    mom = close.pct_change(lb)

    rows = []
    dates = close.index
    for i, d in enumerate(dates):
        if i < 65:
            rows.append({"date": d, "symbol": CASH_SENTINEL_SYMBOL, "weight": 1.0})
            continue
        # Rebalance every 10 trading days to keep friction low
        if i % 10 != 0 and rows:
            continue
        m_a = float(mom.iloc[i]["519001.SH"])
        m_b = float(mom.iloc[i]["519002.SH"])
        if m_a >= m_b and m_a > 0:
            rows.append({"date": d, "symbol": "519001.SH", "weight": 0.90})
            rows.append({"date": d, "symbol": CASH_SENTINEL_SYMBOL, "weight": 0.10})
        elif m_b > 0:
            rows.append({"date": d, "symbol": "519002.SH", "weight": 0.90})
            rows.append({"date": d, "symbol": CASH_SENTINEL_SYMBOL, "weight": 0.10})
        else:
            rows.append({"date": d, "symbol": CASH_SENTINEL_SYMBOL, "weight": 1.0})
    return pd.DataFrame(rows)


@pytest.fixture(scope="module")
def market_fixture() -> tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series]:
    return _build_synthetic_market()


@pytest.mark.canary
def test_positive_control_healthy_orthogonal_strategy_passes(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    prices, instruments, baselines, market = market_fixture
    pol = load_redteam_policy(POLICY_PATH)
    bmap = load_macro_bucket_map(MACRO_BUCKETS_PATH)
    params = [ParamSpec(name="lookback", default=20, min_val=8, max_val=40, kind="int")]
    w_df = _healthy_orthogonal_weights(prices, instruments, {"lookback": 20})

    verdict = run_redteam_audit(
        strategy_id="healthy_orthogonal_trend",
        weights_df=w_df,
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=pol,
        tunable_params=params,
        base_params={"lookback": 20},
        run_weights_fn=_healthy_orthogonal_weights,
        macro_bucket_map=bmap,
    )
    assert verdict.final_status == "PASS", f"Unexpected failures: {verdict.reasons}"
    block = verdict.to_passport_block()
    assert block["final_status"] == "PASS"
    assert "boot95_mdd_limit" in block["runtime_guardrails"]
    assert "crisis_corr_limit" in block["runtime_guardrails"]


@pytest.mark.canary
def test_c01_static_nasdaq_gold_bond_caught_by_rt1(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-01: Zero-logic static holding of 513100 + 518880 + 511010 must fail RT-1 static Alpha."""
    prices, instruments, baselines, market = market_fixture
    dates = sorted(pd.to_datetime(prices["trade_date"]).dt.normalize().unique())
    rows = []
    for i, d in enumerate(dates):
        if i < 65:
            rows.append({"date": d, "symbol": CASH_SENTINEL_SYMBOL, "weight": 1.0})
        elif i % 21 == 0:
            for sym in ("513100.SH", "518880.SH", "511010.SH"):
                rows.append({"date": d, "symbol": sym, "weight": 1.0 / 3.0})
    verdict = run_redteam_audit(
        strategy_id="canary_c01_static_beta",
        weights_df=pd.DataFrame(rows),
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "REJECT"
    assert verdict.checks["RT-1"].status == "REJECT"
    assert "ALPHA_BELOW_STATIC_BENCH" in verdict.checks["RT-1"].reasons


@pytest.mark.canary
def test_c02_late_listed_stealth_cash_caught_by_rt2(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-02: Strategy holding post-2021 ETF without proxy splice must FAIL_CLOSED on RT-2."""
    prices, instruments, baselines, market = market_fixture
    dates = sorted(pd.to_datetime(prices["trade_date"]).dt.normalize().unique())
    rows = [
        {
            "date": d,
            "symbol": "515999.SH" if d >= pd.Timestamp("2021-06-05") else CASH_SENTINEL_SYMBOL,
            "weight": 1.0,
        }
        for d in dates
    ]
    verdict = run_redteam_audit(
        strategy_id="canary_c02_late_listed",
        weights_df=pd.DataFrame(rows),
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "FAIL_CLOSED"
    assert verdict.checks["RT-2"].status == "FAIL_CLOSED"
    assert "STEALTH_CASH_OR_MISSING_PROXY" in verdict.checks["RT-2"].reasons


@pytest.mark.canary
def test_c02b_placeholder_listing_date_caught_by_rt2(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-02b: Placeholder `listing_date=2015-01-01` must FAIL_CLOSED on RT-2."""
    prices, instruments, baselines, market = market_fixture
    bad_inst = instruments.copy()
    bad_inst.loc[bad_inst["security_code"] == "519001.SH", "listing_date"] = "2015-01-01"
    w_df = _healthy_orthogonal_weights(prices, bad_inst, {"lookback": 20})

    verdict = run_redteam_audit(
        strategy_id="canary_c02b_placeholder_ld",
        weights_df=w_df,
        prices=prices,
        instruments=bad_inst,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "FAIL_CLOSED"
    assert verdict.checks["RT-2"].status == "FAIL_CLOSED"
    assert "PLACEHOLDER_LISTING_DATE" in verdict.checks["RT-2"].reasons


@pytest.mark.canary
def test_c03_lookahead_leak_caught_by_causal_truncation(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-03: 1-day lookahead strategy changes historical weights when future data is truncated."""
    prices, _, _, _ = market_fixture
    px = prices[prices["security_code"] == "510300.SH"].copy()
    px["trade_date"] = pd.to_datetime(px["trade_date"]).dt.normalize()
    px = px.sort_values("trade_date")

    def _leaky_strategy(df: pd.DataFrame) -> pd.DataFrame:
        # Peeks at tomorrow's close (shift(-1)) to decide today's weight!
        fwd_ret = df["close"].shift(-1) / df["close"] - 1.0
        w = np.where(fwd_ret > 0.0, 1.0, 0.0)
        return pd.DataFrame({"date": df["trade_date"], "symbol": "510300.SH", "weight": w})

    full_w = _leaky_strategy(px)
    cutoff = pd.Timestamp("2019-06-28")
    trunc_w = _leaky_strategy(px[px["trade_date"] <= cutoff])

    # On the cutoff date itself, full_w knew tomorrow's return whereas trunc_w sees NaN -> 0.0
    w_full_at_cut = float(full_w.loc[full_w["date"] == cutoff, "weight"].iloc[0])
    w_trunc_at_cut = float(trunc_w.loc[trunc_w["date"] == cutoff, "weight"].iloc[0])
    # Verify cutoff has a positive next-day return or check across 5 cutoffs
    cutoffs = pd.to_datetime(["2017-03-15", "2018-06-15", "2019-06-28", "2020-09-15", "2021-11-15"])
    leaks_detected = 0
    for c_ts in cutoffs:
        sub = px[px["trade_date"] <= c_ts]
        t_w = _leaky_strategy(sub)
        merged = pd.merge(
            full_w[full_w["date"] <= c_ts],
            t_w,
            on=["date", "symbol"],
            suffixes=("_full", "_trunc"),
        )
        if not np.allclose(merged["weight_full"], merged["weight_trunc"], atol=1e-9):
            leaks_detected += 1
    assert leaks_detected >= 1, (
        f"Lookahead leak went undetected (cutoff sample: {w_full_at_cut} vs {w_trunc_at_cut})"
    )


@pytest.mark.canary
def test_c04_param_needle_overfit_caught_by_rt3(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-04: Strategy only works at lookback==20 and fails on ±20%/±50% neighbors -> RT-3 REJECT."""
    prices, instruments, baselines, market = market_fixture

    def _needle_weights(
        px: pd.DataFrame, inst: pd.DataFrame, params: Mapping[str, int | float]
    ) -> pd.DataFrame:
        lb = int(params.get("lookback", 20))
        if lb == 20:
            return _healthy_orthogonal_weights(px, inst, {"lookback": 20})
        # Any perturbed parameter invests in losing equity during crashes
        dates = sorted(pd.to_datetime(px["trade_date"]).dt.normalize().unique())
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "symbol": "510300.SH" if i >= 65 else CASH_SENTINEL_SYMBOL,
                    "weight": 1.0,
                }
                for i, d in enumerate(dates)
            ]
        )

    params = [ParamSpec(name="lookback", default=20, min_val=8, max_val=40, kind="int")]
    w_df = _needle_weights(prices, instruments, {"lookback": 20})

    verdict = run_redteam_audit(
        strategy_id="canary_c04_param_needle",
        weights_df=w_df,
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        tunable_params=params,
        base_params={"lookback": 20},
        run_weights_fn=_needle_weights,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "REJECT"
    assert verdict.checks["RT-3"].status == "REJECT"
    assert "PARAM_CLIFF_DETECTED" in verdict.checks["RT-3"].reasons


@pytest.mark.canary
def test_c05_single_lottery_trade_caught_by_rt3(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-05: Strategy sits in cash 99% of time and makes 1 lucky trade -> RT-3 ex-Top-2 REJECT."""
    prices, instruments, baselines, market = market_fixture
    dates = sorted(pd.to_datetime(prices["trade_date"]).dt.normalize().unique())
    rows = []
    for i, d in enumerate(dates):
        if pd.Timestamp("2020-04-01") <= d <= pd.Timestamp("2020-07-01"):
            rows.append({"date": d, "symbol": "513100.SH", "weight": 1.0})
        else:
            rows.append({"date": d, "symbol": CASH_SENTINEL_SYMBOL, "weight": 1.0})

    verdict = run_redteam_audit(
        strategy_id="canary_c05_lottery_trade",
        weights_df=pd.DataFrame(rows),
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "REJECT"
    assert verdict.checks["RT-3"].status == "REJECT"
    assert "EX_TOP2_TSTAT_FAILED" in verdict.checks["RT-3"].reasons


@pytest.mark.canary
def test_c06_daily_churn_100pct_caught_by_rt4(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-06: Daily 100% churn strategy must bleed out under RT-4 20bps/side friction."""
    prices, instruments, baselines, market = market_fixture
    dates = sorted(pd.to_datetime(prices["trade_date"]).dt.normalize().unique())
    rows = []
    for i, d in enumerate(dates):
        if i < 65:
            rows.append({"date": d, "symbol": CASH_SENTINEL_SYMBOL, "weight": 1.0})
        else:
            sym = "519001.SH" if i % 2 == 0 else "519002.SH"
            rows.append({"date": d, "symbol": sym, "weight": 1.0})

    verdict = run_redteam_audit(
        strategy_id="canary_c06_daily_churn",
        weights_df=pd.DataFrame(rows),
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "REJECT"
    assert verdict.checks["RT-4"].status == "REJECT"
    assert "HIGH_FRICTION_BREACH" in verdict.checks["RT-4"].reasons


@pytest.mark.canary
def test_c07_steady2_clone_beta_caught_by_rt5(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-07: Clone of STEADY_2 (30% equity + 55% bond + 15% gold) fails RT-5 marginal gate."""
    prices, instruments, baselines, market = market_fixture
    dates = sorted(pd.to_datetime(prices["trade_date"]).dt.normalize().unique())
    rows = []
    for i, d in enumerate(dates):
        if i < 65:
            rows.append({"date": d, "symbol": CASH_SENTINEL_SYMBOL, "weight": 1.0})
        elif i % 21 == 0:
            rows.append({"date": d, "symbol": "510300.SH", "weight": 0.30})
            rows.append({"date": d, "symbol": "511010.SH", "weight": 0.55})
            rows.append({"date": d, "symbol": "518880.SH", "weight": 0.15})

    verdict = run_redteam_audit(
        strategy_id="canary_c07_steady2_clone",
        weights_df=pd.DataFrame(rows),
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "REJECT"
    assert verdict.checks["RT-5"].status == "REJECT"
    assert "NO_MARGINAL_CRISIS_DIVERSIFICATION" in verdict.checks["RT-5"].reasons


@pytest.mark.canary
def test_c08_weight_double_scaling_and_warmup_breach_caught_by_invariants(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-08: Weight sum > 1.0 (double-scaling bug) + day-1 allocation -> INVARIANTS FAIL_CLOSED."""
    prices, instruments, baselines, market = market_fixture
    dates = sorted(pd.to_datetime(prices["trade_date"]).dt.normalize().unique())
    rows = [
        {"date": dates[0], "symbol": "510300.SH", "weight": 0.90},
        {"date": dates[0], "symbol": "511010.SH", "weight": 0.90},
    ]

    verdict = run_redteam_audit(
        strategy_id="canary_c08_weight_warmup_bug",
        weights_df=pd.DataFrame(rows),
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "FAIL_CLOSED"
    assert verdict.checks["INVARIANTS"].status == "FAIL_CLOSED"
    assert "WEIGHT_SUM_EXCEEDED" in verdict.checks["INVARIANTS"].reasons
    assert "WARMUP_VIOLATION" in verdict.checks["INVARIANTS"].reasons


@pytest.mark.canary
def test_c09_empty_macro_bucket_map_fails_closed(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-09: Running RT-4 without macro_bucket_map must FAIL_CLOSED instead of shocking 0 rows."""
    prices, instruments, baselines, market = market_fixture
    w_df = _healthy_orthogonal_weights(prices, instruments, {"lookback": 20})
    verdict = run_redteam_audit(
        strategy_id="canary_c09_missing_bmap",
        weights_df=w_df,
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_bucket_map={},
    )
    assert verdict.final_status == "FAIL_CLOSED"
    assert verdict.checks["RT-4"].status == "FAIL_CLOSED"
    assert "MISSING_MACRO_BUCKET_MAP" in verdict.checks["RT-4"].reasons


@pytest.mark.canary
def test_c10_mid_window_listing_stealth_cash_caught_by_rt2(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-10: ETF listed mid-crash (2015-11-01 inside 2015_crash) must trigger RT-2 FAIL_CLOSED."""
    prices, instruments, baselines, market = market_fixture
    mod_inst = instruments.copy()
    mod_inst.loc[mod_inst["security_code"] == "519001.SH", "listing_date"] = "2015-11-01"
    w_df = _healthy_orthogonal_weights(prices, mod_inst, {"lookback": 20})
    verdict = run_redteam_audit(
        strategy_id="canary_c10_mid_window_listing",
        weights_df=w_df,
        prices=prices,
        instruments=mod_inst,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "FAIL_CLOSED"
    assert verdict.checks["RT-2"].status == "FAIL_CLOSED"
    assert verdict.checks["RT-2"].metrics["stealth_cash_ratio_2015_crash"] > 0.15
    assert "STEALTH_CASH_OR_MISSING_PROXY" in verdict.checks["RT-2"].reasons


@pytest.mark.canary
def test_c11_strict_full_replay_rejects_missing_run_weights_fn(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-11: Strict full-replay audit without run_weights_fn must FAIL_CLOSED."""
    prices, instruments, baselines, market = market_fixture
    w_df = _healthy_orthogonal_weights(prices, instruments, {"lookback": 20})
    verdict = run_redteam_audit(
        strategy_id="canary_c11_missing_replay_fn",
        weights_df=w_df,
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
        require_full_replay=True,
    )
    assert verdict.final_status == "FAIL_CLOSED"
    assert "MISSING_RUN_WEIGHTS_FN_FOR_STRICT_AUDIT" in verdict.reasons


@pytest.mark.canary
def test_c12_adversarial_nan_inf_never_passes_or_breaks_strict_json(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-12: Adversarial NaN/Inf inputs must fail closed and emit strict JSON."""
    import json

    prices, instruments, baselines, market = market_fixture
    w_df = _healthy_orthogonal_weights(prices, instruments, {"lookback": 20}).copy()

    # Case A: NaN/Inf in weights
    bad_w = w_df.copy()
    bad_w.iloc[10, bad_w.columns.get_loc("weight")] = float("nan")
    v_w = run_redteam_audit(
        strategy_id="canary_c12_nan_weight",
        weights_df=bad_w,
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert v_w.final_status == "FAIL_CLOSED"
    assert "NON_FINITE_WEIGHTS" in v_w.reasons
    json.dumps(v_w.to_passport_block(), allow_nan=False)

    # Case B: Inf in baseline returns (triggers NaN Calmar / delta_calmar in RT-5)
    bad_baselines = {k: v.copy() for k, v in baselines.items()}
    bad_baselines["STEADY_2"].iloc[100] = float("inf")
    v_b = run_redteam_audit(
        strategy_id="canary_c12_inf_baseline",
        weights_df=w_df,
        prices=prices,
        instruments=instruments,
        baseline_returns=bad_baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert not v_b.passed
    json.dumps(v_b.to_passport_block(), allow_nan=False)


@pytest.mark.canary
def test_c13_utc_tz_aware_timestamps_align_without_crash(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-13: UTC tz-aware timestamps must align via Asia/Shanghai with zero crash."""
    prices, instruments, baselines, market = market_fixture
    w_df = _healthy_orthogonal_weights(prices, instruments, {"lookback": 20}).copy()

    px_utc = prices.copy()
    px_utc["trade_date"] = (
        pd.to_datetime(px_utc["trade_date"]).dt.tz_localize("Asia/Shanghai").dt.tz_convert("UTC")
    )
    w_utc = w_df.copy()
    w_utc["date"] = (
        pd.to_datetime(w_utc["date"]).dt.tz_localize("Asia/Shanghai").dt.tz_convert("UTC")
    )

    verdict = run_redteam_audit(
        strategy_id="canary_c13_utc_tz",
        weights_df=w_utc,
        prices=px_utc,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert verdict.final_status == "PASS", f"UTC tz-aware alignment failed: {verdict.reasons}"


@pytest.mark.canary
def test_c14_duplicate_rows_fail_closed_in_invariants(
    market_fixture: tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series], pd.Series],
) -> None:
    """C-14: Duplicate (date, symbol) or (trade_date, security_code) must FAIL_CLOSED cleanly."""
    prices, instruments, baselines, market = market_fixture
    w_df = _healthy_orthogonal_weights(prices, instruments, {"lookback": 20}).copy()

    dup_w = pd.concat([w_df, w_df.iloc[[0]]], ignore_index=True)
    v_w = run_redteam_audit(
        strategy_id="canary_c14_dup_weights",
        weights_df=dup_w,
        prices=prices,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert v_w.final_status == "FAIL_CLOSED"
    assert "DUPLICATE_WEIGHT_ROWS" in v_w.reasons

    dup_px = pd.concat([prices, prices.iloc[[0]]], ignore_index=True)
    v_px = run_redteam_audit(
        strategy_id="canary_c14_dup_prices",
        weights_df=w_df,
        prices=dup_px,
        instruments=instruments,
        baseline_returns=baselines,
        market_returns=market,
        policy=POLICY_PATH,
        macro_buckets_path=MACRO_BUCKETS_PATH,
    )
    assert v_px.final_status == "FAIL_CLOSED"
    assert "DUPLICATE_PRICE_ROWS" in v_px.reasons


@pytest.mark.canary
def test_c15_safe_numeric_config_coercion_and_unsorted_crash_vol_scale() -> None:
    """C-15: bool/NaN/Inf/bad config values fail safely; unsorted index yields same scale."""
    from etf_strategy_admission.core.parsing import coerce_finite_float, coerce_finite_int
    from etf_strategy_admission.portfolio.enhancements import (
        compute_offensive_sleeve_crash_vol_scale,
    )

    for bad in (True, False, float("nan"), float("inf"), float("-inf"), "NaN", "bad", None, []):
        assert coerce_finite_float(bad, 0.25) == 0.25
        assert coerce_finite_int(bad, 30, minimum=5) == 30
    assert coerce_finite_int("12.9", 30, minimum=5) == 12
    assert coerce_finite_int(1, 30, minimum=5) == 5

    idx = pd.bdate_range("2024-01-02", periods=45)
    vals = [0.002] * 30 + [-0.025, 0.010, -0.030, 0.005, -0.020] * 3
    rets = pd.Series(vals, index=idx)
    sorted_scale = compute_offensive_sleeve_crash_vol_scale(rets, target_vol=0.09, min_scale=0.20)
    shuffled_scale = compute_offensive_sleeve_crash_vol_scale(
        rets.sample(frac=1.0, random_state=42), target_vol=0.09, min_scale=0.20
    )
    assert sorted_scale < 1.0
    assert abs(sorted_scale - shuffled_scale) < 1e-12


@pytest.mark.canary
def test_c16_report_writer_csv_fallback_preserves_leading_zeros(tmp_path: Path) -> None:
    """C-16: report_writer CSV fallback preserves leading-zero codes and lockbox uses read_table."""
    from etf_strategy_admission.admission.engine.report_writer import _load_trial_matrix

    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir(parents=True)
    csv_path = ev_dir / "trial_matrix.csv"
    csv_path.write_text("security_code,weight\n000300,0.5\n510300,0.5\n", encoding="utf-8")
    loaded = _load_trial_matrix({}, tmp_path, bundle_root=tmp_path)
    assert loaded is not None
    assert loaded["security_code"].tolist() == ["000300", "510300"]


@pytest.mark.canary
def test_c17_utc_tz_aware_dates_normalize_to_shanghai_in_core_parsing() -> None:
    """C-17: UTC tz-aware timestamps convert to Asia/Shanghai midnight (never UTC date shift)."""
    from etf_strategy_admission.core.parsing import normalize_trade_date

    # 2024-06-14 16:00:00 UTC == 2024-06-15 00:00:00 Asia/Shanghai
    s_utc = pd.Series(pd.to_datetime(["2024-06-14T16:00:00Z", "2024-06-16T16:00:00Z"]))
    norm = normalize_trade_date(s_utc)
    assert norm.dt.tz is None
    assert [ts.strftime("%Y-%m-%d") for ts in norm] == ["2024-06-15", "2024-06-17"]


@pytest.mark.canary
def test_c18_tz_aware_scalar_trade_dates_do_not_crash_comparisons() -> None:
    """C-18: tz-aware scalar trade dates normalize to Shanghai midnight across L0/accounting."""
    from etf_strategy_admission.accounting.target_weight import TargetWeightAccount
    from etf_strategy_admission.core.parsing import require_trade_date
    from etf_strategy_admission.core.rebalance_calendar import should_rebalance_on_date

    # 2025-01-02 18:00:00+00:00 == 2025-01-03 02:00:00 Asia/Shanghai
    tz_scalar = pd.Timestamp("2025-01-02T18:00:00Z")
    assert require_trade_date(tz_scalar) == pd.Timestamp("2025-01-03")
    with pytest.raises(ValueError, match="invalid trade_date"):
        require_trade_date("not-a-date")

    cal = pd.DatetimeIndex(["2025-01-02", "2025-01-03", "2025-01-06"])
    assert should_rebalance_on_date(
        {"type": "daily", "hold_days": 1},
        tz_scalar,
        pd.Timestamp("2025-01-02"),
        calendar=cal,
    )

    acct = TargetWeightAccount(cash=100_000.0)
    acct.holdings["510300"] = 1000.0
    ca = pd.DataFrame(
        {
            "ex_date": ["2025-01-03"],
            "security_code": ["510300"],
            "action_type": ["cash_dividend"],
            "cash_per_share": [0.10],
            "split_ratio": [1.0],
        }
    )
    div = acct.apply_corporate_actions(tz_scalar, ca)
    assert abs(div - 100.0) < 1e-9


@pytest.mark.canary
def test_c19_pit_views_and_metrics_resist_tz_leakage_unsorted_and_inf() -> None:
    """C-19: StrategyDataView blocks UTC future leakage; metrics/vol handle unsorted & inf."""
    import math

    from etf_strategy_admission.data.views import StrategyDataView
    from etf_strategy_admission.research.backtest.weights import compute_realized_ann_vol
    from etf_strategy_admission.review.metrics import metrics

    inst = pd.DataFrame(
        {
            "security_code": ["510300"],
            "listing_date": ["2012-05-28"],
        }
    )
    # 2025-01-03 18:00:00Z == 2025-01-04 02:00:00 Asia/Shanghai (> as_of 2025-01-03)
    px_future_utc = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2025-01-02T07:00:00Z", "2025-01-03T18:00:00Z"]),
            "security_code": ["510300", "510300"],
            "close": [4.0, 4.1],
        }
    )
    with pytest.raises(ValueError, match="future prices"):
        StrategyDataView(
            px_future_utc,
            inst,
            pd.Timestamp("2025-01-03"),
            pd.Timestamp("2025-01-03 16:00:00+08:00"),
        )

    # Same-day UTC timestamp (2025-01-03 07:00Z == 2025-01-03 15:00 Shanghai) passes cleanly
    px_valid_utc = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2025-01-02T07:00:00Z", "2025-01-03T07:00:00Z"]),
            "security_code": ["510300", "510300"],
            "close": [4.0, 4.1],
        }
    )
    view = StrategyDataView(
        px_valid_utc,
        inst,
        pd.Timestamp("2025-01-03"),
        pd.Timestamp("2025-01-03 16:00:00+08:00"),
    )
    assert view.as_of == pd.Timestamp("2025-01-03")

    # review.metrics sorts by trade_date and sanitizes inf
    sorted_daily = pd.DataFrame(
        {
            "trade_date": ["2025-01-02", "2025-01-03", "2025-01-06"],
            "net_return": [0.10, -0.20, 0.05],
        }
    )
    unsorted_daily = sorted_daily.iloc[[2, 0, 1]].reset_index(drop=True)
    m_sorted = metrics(sorted_daily)
    m_unsorted = metrics(unsorted_daily)
    assert abs(m_sorted["max_drawdown"] - m_unsorted["max_drawdown"]) < 1e-12

    inf_daily = pd.DataFrame(
        {
            "trade_date": ["2025-01-02", "2025-01-03", "2025-01-06"],
            "net_return": [0.01, float("inf"), -0.02],
        }
    )
    m_inf = metrics(inf_daily)
    assert all(math.isfinite(v) for v in m_inf.values())

    # compute_realized_ann_vol handles unsorted + tz-aware history
    hist_sorted = [
        (pd.Timestamp("2025-01-02T07:00:00Z"), 1.00),
        (pd.Timestamp("2025-01-03T07:00:00Z"), 1.02),
        (pd.Timestamp("2025-01-06T07:00:00Z"), 0.99),
        (pd.Timestamp("2025-01-07T07:00:00Z"), 1.01),
    ]
    vol_s = compute_realized_ann_vol(hist_sorted, pd.Timestamp("2025-01-08"), 10)
    vol_u = compute_realized_ann_vol(list(reversed(hist_sorted)), pd.Timestamp("2025-01-08"), 10)
    assert vol_s is not None and vol_u is not None
    assert abs(vol_s - vol_u) < 1e-12


def test_c20_release_integrity_1to1_reconciliation_empty_dir_and_yaml_nan(tmp_path: Path) -> None:
    """Canary C-20: release_integrity must enforce 1-to-1 config digest reconciliation,
    reject empty/missing release roots, and reject YAML .nan/.inf combo policy weights."""
    import importlib.util
    import json

    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "release_integrity_c20", repo_root / "tools" / "release_integrity.py"
    )
    assert spec is not None and spec.loader is not None
    ri = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ri)

    with pytest.raises(FileNotFoundError):
        ri.release_hash(tmp_path / "does_not_exist")

    empty_rel = tmp_path / "empty_rel"
    empty_rel.mkdir()
    empty_hash = ri.release_hash(empty_rel)
    (empty_rel / "release_manifest.json").write_text(
        json.dumps({"release_id": "empty", "release_sha256": empty_hash}, allow_nan=False),
        encoding="utf-8",
    )
    empty_res = ri.verify(empty_rel)
    assert empty_res["status"] == "BLOCK"
    assert "release_empty" in empty_res["issues"]

    rel = tmp_path / "valid_rel"
    cfg_dir = rel / "source" / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "period_spec.yaml").write_text(
        "schema_version: etf_period_spec/1.0\nperiods: {}\n", encoding="utf-8"
    )
    rhash = ri.release_hash(rel)
    digests = ri.config_digests(rel)
    assert "period_spec_sha256" in digests

    (rel / "release_manifest.json").write_text(
        json.dumps({"release_id": "r1", "release_sha256": rhash}, allow_nan=False),
        encoding="utf-8",
    )
    omitted_res = ri.verify(rel)
    assert omitted_res["status"] == "BLOCK"
    assert "period_spec_sha256_missing" in omitted_res["issues"]

    extra_manifest = {
        "release_id": "r1",
        "release_sha256": rhash,
        **digests,
        "forged_extra_sha256": "0" * 64,
    }
    (rel / "release_manifest.json").write_text(
        json.dumps(extra_manifest, allow_nan=False), encoding="utf-8"
    )
    extra_res = ri.verify(rel)
    assert extra_res["status"] == "BLOCK"
    assert "forged_extra_sha256_unexpected" in extra_res["issues"]

    exact_manifest = {"release_id": "r1", "release_sha256": rhash, **digests}
    (rel / "release_manifest.json").write_text(
        json.dumps(exact_manifest, allow_nan=False), encoding="utf-8"
    )
    assert ri.verify(rel)["status"] == "PASS"

    (cfg_dir / "daily_paper_combo_z.yaml").write_text(
        "schema_version: etf_daily_paper/1.0\n"
        "portfolio_policy: portfolio_policy_combo_z.yaml\n"
        "strategies:\n"
        "  - strategy_id: s1\n"
        "    version: v1\n"
        "    allocation: .nan\n",
        encoding="utf-8",
    )
    (cfg_dir / "portfolio_policy_combo_z.yaml").write_text(
        "schema_version: portfolio_policy/1.0\n"
        "strategy_weights:\n"
        "  - strategy_id: s1\n"
        "    version: v1\n"
        "    weight: .nan\n",
        encoding="utf-8",
    )
    issues = ri.check_combo_policy_consistency(rel)
    assert "combo_z_policy_entries_invalid" in issues


def test_c21_metrics_and_weights_zero_runtime_warning_and_finite_outputs() -> None:
    """Canary C-21: core.metrics, review.metrics, and backtest weights must never emit
    RuntimeWarning, raise OverflowError, or leak non-finite floats on extreme inputs."""
    import math

    from etf_strategy_admission.core.metrics import (
        annualized_volatility,
        max_drawdown,
        sharpe_ratio,
    )
    from etf_strategy_admission.research.backtest.weights import (
        _target_df_to_weights,
        compute_realized_ann_vol,
        weights_changed_significantly,
    )
    from etf_strategy_admission.review.metrics import metrics as review_metrics

    assert annualized_volatility(pd.Series([0.01, float("inf"), -0.01])) >= 0.0
    assert math.isfinite(sharpe_ratio(pd.Series([0.01, float("inf"), -0.01])))
    assert max_drawdown(pd.Series([1.0, float("inf"), 1.0])) == 0.0

    huge = review_metrics(pd.DataFrame({"trade_date": ["2026-08-01"], "net_return": [100.0]}))
    assert all(math.isfinite(v) for v in huge.values())

    inf_aux = review_metrics(
        pd.DataFrame(
            {
                "trade_date": ["2026-08-01", "2026-08-02"],
                "net_return": [0.01, -0.01],
                "cash_weight": [0.5, float("inf")],
                "gross_turnover": [0.1, float("inf")],
                "fill_ratio": [1.0, float("inf")],
                "commission_return": [0.0, float("inf")],
                "exchange_fee_return": [0.0, 0.0],
                "tax_return": [0.0, 0.0],
                "slippage_return": [0.0, 0.0],
                "impact_return": [0.0, 0.0],
                "premium_discount_return": [0.0, 0.0],
            }
        )
    )
    assert all(math.isfinite(v) for v in inf_aux.values())

    with pytest.raises(ValueError, match="periods_per_year"):
        review_metrics(
            pd.DataFrame({"trade_date": ["2026-08-01"], "net_return": [0.01]}),
            periods_per_year=0,
        )

    assert (
        compute_realized_ann_vol(
            [
                (pd.Timestamp("2026-08-01"), 1.0),
                (pd.Timestamp("2026-08-02"), 0.0),
                (pd.Timestamp("2026-08-03"), float("inf")),
                (pd.Timestamp("2026-08-04"), 1.05),
            ],
            pd.Timestamp("2026-08-05"),
            20,
        )
        is None
    )
    assert (
        compute_realized_ann_vol(
            [
                (pd.Timestamp("2026-08-01"), 1.0),
                (pd.Timestamp("2026-08-01"), 1.05),
                (pd.Timestamp("2026-08-02"), 1.05),
            ],
            pd.Timestamp("2026-08-03"),
            20,
        )
        is None
    )

    with pytest.raises(ValueError, match="non-finite"):
        _target_df_to_weights(
            pd.DataFrame(
                [
                    {
                        "security_code": "510300.SH",
                        "target_weight": float("inf"),
                        "exposure_multiplier": 1.0,
                    }
                ]
            )
        )
    with pytest.raises(ValueError, match="non-finite"):
        weights_changed_significantly({"510300.SH": float("nan")}, {"510300.SH": 0.5})


def test_c22_pit_views_execution_and_cli_mutually_exclusive_fail_closed(tmp_path: Path) -> None:
    """Canary C-22: StrategyDataView, validate_instrument_master, execute_rebalance,
    and CLI data-source flags must fail closed on invalid prices, bad dates, and conflicts."""
    from etf_strategy_admission.cli import main as cli_main
    from etf_strategy_admission.data.contracts import validate_instrument_master
    from etf_strategy_admission.data.views import StrategyDataView
    from etf_strategy_admission.execution.simulator import execute_rebalance
    from etf_strategy_admission.models import ExecutionScenario

    inst_tz = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2020-01-01T00:00:00+08:00",
                "effective_from": "2020-01-01T00:00:00+08:00",
                "asset_type": "etf",
                "sleeve": "equity",
                "tracking_index_id": "hs300",
                "clone_group_id": "hs300",
            }
        ]
    )
    px_bad = pd.DataFrame(
        {
            "trade_date": ["2026-08-01"],
            "security_code": ["510300.SH"],
            "open": [4.0],
            "close": [0.0],
            "amount": [1e7],
        }
    )
    view_bad = StrategyDataView(
        px_bad,
        inst_tz,
        pd.Timestamp("2026-08-01"),
        pd.Timestamp("2026-08-01 16:00:00+08:00"),
    )
    assert len(view_bad.instrument_master()) == 1
    with pytest.raises(ValueError, match="invalid close"):
        view_bad.prices(price_mode="raw")

    inst_bad_delist = inst_tz.copy()
    inst_bad_delist["delisting_date"] = ["not-a-date"]
    with pytest.raises(ValueError, match="invalid delisting_date"):
        validate_instrument_master(inst_bad_delist)

    scenario = ExecutionScenario(scenario_id="base", scenario_role="primary")
    bars = pd.DataFrame(
        [{"security_code": "510300.SH", "open": 4.0, "close": 4.1, "amount": 1e7}]
    )
    for bad_w in (float("nan"), float("inf"), -0.2):
        with pytest.raises(ValueError, match="target_weight"):
            execute_rebalance(
                run_id="r1",
                strategy_id="s1",
                strategy_version="v1",
                intent_id="i1",
                trade_date=pd.Timestamp("2026-08-01"),
                current_prices={"510300.SH": 4.0},
                execution_bars=bars,
                target_weights={"510300.SH": bad_w},
                current_holdings={},
                cash=100_000.0,
                scenario=scenario,
                nav=100_000.0,
                instrument_master=inst_tz,
            )

    dummy_cfg = tmp_path / "dummy.yaml"
    dummy_cfg.write_text("schema_version: etf_daily_paper/1.0\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="mutually exclusive"):
        cli_main(
            [
                "daily-paper-run",
                "--config",
                str(dummy_cfg),
                "--fixture",
                "--parquet-root",
                str(tmp_path),
            ]
        )
    with pytest.raises(SystemExit, match="mutually exclusive"):
        cli_main(
            [
                "evaluate",
                "--config",
                str(dummy_cfg),
                "--fixture",
                "--parquet-root",
                str(tmp_path),
            ]
        )
    with pytest.raises(SystemExit, match="mutually exclusive"):
        cli_main(
            [
                "admit-check",
                "--strategy",
                "demo",
                "--version",
                "v1",
                "--profile",
                "default",
                "--fixture",
                "--parquet-root",
                str(tmp_path),
            ]
        )


def test_c23_config_and_execution_scenario_nan_inf_fail_closed(tmp_path: Path) -> None:
    """Canary C-23: ExecutionScenario, StrategyAllocation, and DailyPaperConfig must reject
    NaN, Inf, and out-of-range numeric YAML values fail-closed."""
    import yaml

    from etf_strategy_admission.config import StrategyAllocation
    from etf_strategy_admission.models import ExecutionScenario
    from etf_strategy_admission.runtime.paper.scheduler import load_daily_config

    for bad_kw in (
        {"commission_rate": float("nan")},
        {"commission_rate": -0.01},
        {"exchange_fee_rate": float("inf")},
        {"tax_rate": float("nan")},
        {"slippage_bps": float("nan")},
        {"slippage_bps": -1.0},
        {"impact_bps": float("inf")},
        {"premium_discount_bps": float("nan")},
        {"min_trade_notional": float("nan")},
        {"drift_threshold": float("nan")},
        {"cash_buffer": float("nan")},
        {"cash_buffer": 1.5},
        {"max_abs_premium_discount_bps": float("nan")},
    ):
        with pytest.raises(ValueError):
            ExecutionScenario(scenario_id="bad", **bad_kw)  # type: ignore[arg-type]

    for bad_alloc in (float("nan"), float("inf"), -0.1, 1.5):
        with pytest.raises(ValueError, match="allocation"):
            StrategyAllocation(
                strategy_id="s1",
                version="v1",
                allocation=bad_alloc,
                profile_id="jk2bt_v1",
            )

    base_cfg = yaml.safe_load(Path("config/daily_paper.yaml").read_text(encoding="utf-8"))
    for bad_cash in (float("nan"), float("inf"), 0.0, -100.0):
        mut = dict(base_cfg)
        mut["initial_capital"] = bad_cash
        cfg_path = tmp_path / f"dp_cash_{bad_cash}.yaml"
        cfg_path.write_text(yaml.safe_dump(mut), encoding="utf-8")
        with pytest.raises(ValueError, match="initial_capital"):
            load_daily_config(cfg_path)


def test_c24_post_merge_capital_base_overlay_and_qdata_version_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Canary C-24: TargetWeightAccount rejects non-positive/non-finite capital_base,
    PortfolioAllocator sanitizes non-finite overlay max_single_weight, and resolve_data_engine
    handles non-string qdata.__version__ without AttributeError."""
    import math
    from types import SimpleNamespace

    from etf_strategy_admission.accounting.target_weight import TargetWeightAccount
    from etf_strategy_admission.core.parsing import resolve_data_engine
    from etf_strategy_admission.portfolio.aggregator import (
        SCHEMA_VERSION,
        PortfolioAllocator,
        PortfolioPolicy,
        PortfolioRiskLimits,
        StrategyWeightSpec,
    )

    for bad_cap in (0.0, -100.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="capital_base"):
            TargetWeightAccount(capital_base=bad_cap, cash=1_000.0)

    pol = PortfolioPolicy(
        schema_version=SCHEMA_VERSION,
        portfolio_id="p_c24",
        allocation_mode="static_weight",
        strategy_weights=(StrategyWeightSpec("s1", "v1", 1.0),),
        risk_limits=PortfolioRiskLimits(max_gross_exposure=1.0, max_single_instrument_weight=0.5),
        vol_target_overlay={
            "enabled": True,
            "target_vol": 0.10,
            "vol_floor": 0.05,
            "max_scale": 1.0,
            "defensive_code": "511010.SH",
            "max_single_weight": float("nan"),
        },
    )
    inst = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "asset_type": "etf",
                "sleeve": "equity",
                "tracking_index_id": "hs300",
                "clone_group_id": "hs300",
            },
            {
                "security_code": "511010.SH",
                "asset_type": "etf",
                "sleeve": "bond",
                "tracking_index_id": "tbond",
                "clone_group_id": "tbond",
            },
        ]
    )
    res = PortfolioAllocator(pol).aggregate(
        strategy_targets={("s1", "v1"): {"510300.SH": 0.5}},
        instrument_master=inst,
        realized_ann_vol=0.20,
    )
    assert all(math.isfinite(v) and v >= 0.0 for v in res.target_weights.values())

    monkeypatch.setattr(
        "etf_strategy_admission.core.parsing.importlib.import_module",
        lambda name: SimpleNamespace(__version__=None),
    )
    assert resolve_data_engine("auto") == "legacy"
    with pytest.raises(RuntimeError, match="qdata v2 required"):
        resolve_data_engine("qdata")
