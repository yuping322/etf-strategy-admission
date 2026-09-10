from __future__ import annotations

import importlib

import numpy as np
import pandas as pd
import pytest


def _universe(codes: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "security_code": codes,
            "sleeve": ["broad_style"] * len(codes),
            "tracking_index_id": [f"IDX{i}" for i in range(len(codes))],
            "clone_group_id": [f"CLONE{i}" for i in range(len(codes))],
        }
    )


def _prices(codes: list[str], periods: int = 140) -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=periods, freq="B")
    rows = []
    for number, code in enumerate(codes):
        values = 100.0 * np.exp(np.linspace(0.0, 0.6 + number * 0.1, periods))
        rows.extend(
            {"trade_date": date, "security_code": code, "close": value}
            for date, value in zip(dates, values, strict=True)
        )
    return pd.DataFrame(rows)


def test_jk2bt_classic_and_r2_source_rankers() -> None:
    prices = _prices(["A", "B"])
    universe = _universe(["A", "B"])
    classic = importlib.import_module("etf_momentum_classic")
    r2 = importlib.import_module("etf_momentum_r2")
    assert not classic.get_jk2bt_rank(prices, universe, 21, 3).empty
    ranked = r2.get_jk2bt_rank(prices, universe, 34, 250)
    assert ranked["score_raw"].notna().all()
    assert ranked.loc[ranked["score_raw"].idxmax(), "security_code"] == "B"


def test_jk2bt_epo_weights_are_nonnegative_and_normalized() -> None:
    epo = importlib.import_module("etf_epo_lowcorr")
    returns = pd.DataFrame(
        {
            "A": [0.01, 0.02, -0.01, 0.01],
            "B": [0.005, 0.01, 0.002, 0.006],
            "C": [-0.01, 0.01, 0.02, 0.005],
        }
    )
    weights = epo.epo_anchored_weights(returns, lambda_=10.0, anchor_weight=0.2)
    assert set(weights) == set(returns.columns)
    assert all(value >= 0 for value in weights.values())
    assert sum(weights.values()) == pytest.approx(1.0)


def test_jk2bt_rsrs_gate_requires_positive_trend() -> None:
    rsrs = importlib.import_module("etf_momentum_rsrs")
    dates = pd.date_range("2024-01-01", periods=80, freq="B")
    close = np.linspace(100, 130, len(dates))
    frame = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": ["000300.XSHG"] * len(dates),
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
        }
    )
    result = rsrs.rsrs_gate(frame, window=18, zscore_window=30, threshold=-10.0)
    assert bool(result["risk_on"])


def test_jk2bt_bbi_and_industry_rankers_use_source_windows() -> None:
    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    frame = pd.DataFrame(
        {
            "trade_date": np.tile(dates, 2),
            "security_code": np.repeat(["A", "B"], len(dates)),
            "close": np.concatenate(
                [np.linspace(100, 140, len(dates)), np.linspace(100, 120, len(dates))]
            ),
            "frequency": "30m",
        }
    )
    universe = _universe(["A", "B"])
    bbi = importlib.import_module("etf_bbi_broad")
    industry = importlib.import_module("etf_industry_rotation")
    broad = bbi.get_intraday_rank(frame, universe, (21, 34, 55, 89), "30m")
    groups = industry.get_intraday_group_rank(frame, universe, (21, 34, 55, 89), "30m")
    assert not broad.empty
    assert not groups.empty


def test_premium_discount_uses_lagged_nav_and_threshold() -> None:
    premium = importlib.import_module("etf_premium_discount")
    dates = pd.date_range("2024-01-01", periods=4, freq="B")
    prices = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "A",
            "close": [100.0, 100.0, 96.0, 95.0],
            "amount": 20_000_000.0,
        }
    )
    nav = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "A",
            "nav": [100.0, 100.0, 100.0, 100.0],
            "iopv": [100.0, 100.0, 100.0, 100.0],
        }
    )
    result = premium.rank_discount(prices, nav, _universe(["A"]), nav_lag=1, max_abs_premium=0.20)
    assert result.loc[result.index[0], "premium"] == pytest.approx(-0.05)
