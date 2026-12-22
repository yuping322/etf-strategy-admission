"""Unit tests for Gate G3: multivariate residual Sharpe and tail correlation."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.review.residual import (
    compute_ols_residual_stats,
    evaluate_g3_residual,
)


def _make_core_ledgers(n_days: int = 1500, seed: int = 42) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2019-01-02", periods=n_days)
    return {
        "core_equity": pd.DataFrame(
            {"trade_date": dates, "net_return": rng.normal(0.00030, 0.011, size=n_days)}
        ),
        "core_bond": pd.DataFrame(
            {"trade_date": dates, "net_return": rng.normal(0.00015, 0.003, size=n_days)}
        ),
        "core_gold": pd.DataFrame(
            {"trade_date": dates, "net_return": rng.normal(0.00020, 0.008, size=n_days)}
        ),
    }


def test_pure_linear_combination_of_core_is_rejected() -> None:
    core = _make_core_ledgers(n_days=1500, seed=101)
    dates = core["core_equity"]["trade_date"]
    cand_ret = (
        0.50 * core["core_equity"]["net_return"]
        + 0.30 * core["core_bond"]["net_return"]
        + 0.20 * core["core_gold"]["net_return"]
    )
    cand_df = pd.DataFrame({"trade_date": dates, "net_return": cand_ret})

    res = evaluate_g3_residual(cand_df, core)

    assert res["status"] == "REJECT"
    assert abs(float(res["metrics"]["residual_sharpe_full"])) < 1e-6
    assert float(res["metrics"]["r_squared_full"]) == pytest.approx(1.0, abs=1e-6)


def test_independent_alpha_stream_passes_g3() -> None:
    core = _make_core_ledgers(n_days=1500, seed=202)
    dates = core["core_equity"]["trade_date"]
    rng = np.random.default_rng(303)
    cand_df = pd.DataFrame(
        {"trade_date": dates, "net_return": rng.normal(0.0010, 0.007, size=len(dates))}
    )

    res = evaluate_g3_residual(cand_df, core)

    assert res["status"] == "PASS"
    assert float(res["metrics"]["residual_sharpe_full"]) >= 0.40
    assert float(res["metrics"]["r_squared_full"]) <= 0.45
    assert float(res["metrics"]["tail_corr_full"]) <= 0.35
    assert float(res["metrics"]["marginal_delta_sharpe"]) >= 0.05


def test_high_tail_corr_on_core_worst_decile_triggers_reject() -> None:
    core = _make_core_ledgers(n_days=1500, seed=404)
    dates = core["core_equity"]["trade_date"]
    core_basket = (
        core["core_equity"]["net_return"]
        + core["core_bond"]["net_return"]
        + core["core_gold"]["net_return"]
    ) / 3.0

    rng = np.random.default_rng(505)
    cand_ret = pd.Series(rng.normal(0.0009, 0.006, size=len(dates)))
    worst_mask = core_basket <= float(core_basket.quantile(0.10))
    cand_ret.loc[worst_mask] = 2.5 * core_basket.loc[worst_mask]

    cand_df = pd.DataFrame({"trade_date": dates, "net_return": cand_ret.to_numpy()})
    res = evaluate_g3_residual(cand_df, core)

    assert float(res["metrics"]["tail_corr_full"]) > 0.55
    assert res["status"] == "REJECT"
    assert "full_tail_corr_above_reject" in res["flags"]


def test_newey_west_t_stat_handles_autocorrelated_residuals_without_nan() -> None:
    n_days = 600
    rng = np.random.default_rng(606)
    dates = pd.bdate_range("2022-01-03", periods=n_days)
    innovations = rng.normal(0.0008, 0.005, size=n_days)
    ar1 = np.empty(n_days, dtype=float)
    ar1[0] = innovations[0]
    for i in range(1, n_days):
        ar1[i] = 0.65 * ar1[i - 1] + innovations[i]

    cand = pd.Series(ar1, index=dates)
    core_df = pd.DataFrame({"c1": rng.normal(0.0, 0.005, size=n_days)}, index=dates)
    stats = compute_ols_residual_stats(cand, core_df, newey_west_lags=5)

    t_alpha = float(stats["newey_west_t_alpha"])
    assert math.isfinite(t_alpha)
    assert t_alpha > 0.0

    zero_stats = compute_ols_residual_stats(pd.Series(0.0, index=dates), core_df)
    assert math.isfinite(float(zero_stats["newey_west_t_alpha"]))


def test_g3_guards_underdetermined_ols_and_invalid_annualization() -> None:
    core_short = _make_core_ledgers(n_days=4, seed=7)
    dates = core_short["core_equity"]["trade_date"]
    cand_short = pd.DataFrame({"trade_date": dates, "net_return": [0.001, -0.002, 0.003, 0.001]})
    core_df = pd.DataFrame(
        {cid: df["net_return"].to_numpy() for cid, df in core_short.items()},
        index=dates,
    )
    ols = compute_ols_residual_stats(
        pd.Series(cand_short["net_return"].to_numpy(), index=dates),
        core_df,
    )
    assert ols["r_squared"] == pytest.approx(0.0)
    assert ols["n_obs"] == 4

    res_short = evaluate_g3_residual(cand_short, core_short)
    assert res_short["status"] == "WATCH"
    assert "insufficient_overlap" in res_short["flags"]

    with pytest.raises(ValueError, match="annualization_days"):
        compute_ols_residual_stats(
            pd.Series([0.01, 0.02], index=dates[:2]),
            core_df.iloc[:2],
            annualization_days=0,
        )
