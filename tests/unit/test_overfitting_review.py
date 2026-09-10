from __future__ import annotations

import pandas as pd

from etf_strategy_admission.review.etf import cross_border_stale_board
from etf_strategy_admission.review.overfitting import (
    benjamini_hochberg,
    probability_of_backtest_overfitting,
    trial_census,
)


def test_trial_census_requires_explicit_trials() -> None:
    missing = trial_census(None)
    assert missing["trial_census_status"] == "missing"
    trials = pd.DataFrame(
        {
            "trial_id": ["a", "b", "c"],
            "p_value": [0.001, 0.02, 0.8],
            "train_metric": [2.0, 1.0, 0.5],
            "test_metric": [0.1, 0.2, 0.3],
        }
    )
    result = trial_census(trials, observed_sharpe=1.0)
    assert result["trial_count_total"] == 3
    assert result["fdr_status"] == "PASS"
    assert result["pbo_status"] == "proxy"


def test_bh_and_pbo_are_deterministic() -> None:
    fdr = benjamini_hochberg(pd.Series([0.01, 0.02, 0.8]))
    assert fdr["fdr_reject"].sum() == 2
    pbo = probability_of_backtest_overfitting(
        pd.DataFrame({"train_metric": [3.0, 2.0], "test_metric": [0.1, 0.4]})
    )
    assert pbo["pbo"] == 1.0


def test_cross_border_stale_requires_explicit_calendar() -> None:
    prices = pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-02", periods=3, freq="B"),
            "security_code": ["513100.SH"] * 3,
            "close": [1.0, 1.0, 1.0],
        }
    )
    instruments = pd.DataFrame({"security_code": ["513100.SH"], "cross_border": [True]})
    missing = cross_border_stale_board(prices, instruments, None)
    assert missing.iloc[0]["evidence_status"] == "data_missing"
    calendar = pd.DataFrame(
        {
            "trade_date": prices["trade_date"],
            "market_open": [True, False, False],
        }
    )
    board = cross_border_stale_board(prices, instruments, calendar, max_stale_days=1)
    assert board.iloc[0]["stale_threshold_status"] == "failed"
