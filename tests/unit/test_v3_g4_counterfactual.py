"""Unit tests for Gate G4: low-rate haircut, rate-spike shock, and LOAO stress."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.review.counterfactual import (
    apply_low_rate_haircut,
    evaluate_g4_counterfactual,
)

BUCKET_MAP = {
    "511010.SH": "CN_LONG_BOND",
    "518880.SH": "GOLD",
    "513100.SH": "US_CROSS_BORDER",
    "159980.SZ": "COMMODITY_NON_GOLD",
    "510300.SH": "CN_EQUITY_BROAD",
    "511880.SH": "CN_CASH_SHORT_BOND",
}


def _const_holdings(dates: pd.DatetimeIndex, weights: dict[str, float]) -> pd.DataFrame:
    frames = [
        pd.DataFrame({"trade_date": dates, "security_code": sym, "actual_weight": float(w)})
        for sym, w in weights.items()
    ]
    return pd.concat(frames, ignore_index=True)


def test_heavy_cn_long_bond_collapses_under_low_rate_haircut_and_shock() -> None:
    dates = pd.bdate_range("2019-01-02", periods=1500)
    rng = np.random.default_rng(11)
    r_bond = rng.normal(0.00008, 0.0020, size=len(dates))  # ~2% annual bond carry
    r_eq = rng.normal(0.00015, 0.010, size=len(dates))

    asset_returns = pd.DataFrame({"511010.SH": r_bond, "510300.SH": r_eq}, index=dates)
    port_ret = 0.90 * r_bond + 0.10 * r_eq
    daily = pd.DataFrame({"trade_date": dates, "net_return": port_ret})
    holdings = _const_holdings(dates, {"511010.SH": 0.90, "510300.SH": 0.10})

    res = evaluate_g4_counterfactual(daily, holdings, asset_returns, BUCKET_MAP)

    assert res["status"] == "REJECT"
    assert "LOW_RATE_FRAGILE" in res["flags"]

    # Direct verification of synthetic rate-spike shock magnitude
    bw = pd.DataFrame({"CN_LONG_BOND": 0.90}, index=dates)
    shocked = apply_low_rate_haircut(
        daily, bw, bond_haircut_bps=-300.0, inject_rate_spike=True, rate_spike_bps=80.0
    )
    expected_spike = -7.5 * (80.0 / 10000.0) * 0.90
    assert float(shocked["rate_spike_adj"].sum()) == pytest.approx(expected_spike, rel=1e-6)


@pytest.mark.parametrize(
    "tailwind_sym,tailwind_bucket",
    [
        ("518880.SH", "GOLD"),
        ("513100.SH", "US_CROSS_BORDER"),
    ],
)
def test_single_tailwind_strategy_rejected_unless_satellite(
    tailwind_sym: str,
    tailwind_bucket: str,
) -> None:
    dates = pd.bdate_range("2019-01-02", periods=1500)
    rng = np.random.default_rng(22)
    r_flat = rng.normal(0.00002, 0.009, size=len(dates))
    r_tw = rng.normal(0.0011, 0.008, size=len(dates))

    asset_returns = pd.DataFrame(
        {"510300.SH": r_flat, tailwind_sym: r_tw},
        index=dates,
    )
    port_ret = 0.20 * r_flat + 0.80 * r_tw
    daily = pd.DataFrame({"trade_date": dates, "net_return": port_ret})
    holdings = _const_holdings(dates, {"510300.SH": 0.20, tailwind_sym: 0.80})

    res_std = evaluate_g4_counterfactual(
        daily, holdings, asset_returns, BUCKET_MAP, is_single_asset_satellite=False
    )
    assert res_std["status"] == "REJECT"
    assert "SINGLE_TAILWIND_DEPENDENT" in res_std["flags"]
    assert tailwind_bucket in res_std["loao"]["dependent_buckets"]

    res_sat = evaluate_g4_counterfactual(
        daily, holdings, asset_returns, BUCKET_MAP, is_single_asset_satellite=True
    )
    assert "SINGLE_TAILWIND_DEPENDENT" not in res_sat["flags"]
    assert res_sat["status"] == "PASS"


def test_balanced_orthogonal_strategy_passes_g4() -> None:
    dates = pd.bdate_range("2019-01-02", periods=1500)
    rng = np.random.default_rng(33)
    asset_returns = pd.DataFrame(
        {
            "159980.SZ": rng.normal(0.00060, 0.008, size=len(dates)),
            "510300.SH": rng.normal(0.00055, 0.009, size=len(dates)),
            "518880.SH": rng.normal(0.00035, 0.007, size=len(dates)),
            "513100.SH": rng.normal(0.00035, 0.009, size=len(dates)),
            "511010.SH": rng.normal(0.00020, 0.0025, size=len(dates)),
        },
        index=dates,
    )
    weights = {
        "159980.SZ": 0.30,
        "510300.SH": 0.30,
        "518880.SH": 0.15,
        "513100.SH": 0.15,
        "511010.SH": 0.10,
    }
    port_ret = sum(w * asset_returns[sym] for sym, w in weights.items())
    daily = pd.DataFrame({"trade_date": dates, "net_return": port_ret.to_numpy()})
    holdings = _const_holdings(dates, weights)

    res = evaluate_g4_counterfactual(daily, holdings, asset_returns, BUCKET_MAP)
    assert res["status"] == "PASS"
    assert res["flags"] == []


def test_g4_fail_closed_edge_cases_and_spike_clamping() -> None:
    dates = pd.bdate_range("2024-01-02", periods=30, tz="Asia/Shanghai")
    daily_tz = pd.DataFrame({"trade_date": dates, "net_return": 0.0005})

    # Empty holdings -> WATCH / HOLDINGS_MISSING
    res_no_hold = evaluate_g4_counterfactual(
        daily_tz,
        pd.DataFrame(),
        pd.DataFrame({"510300.SH": 0.0005}, index=dates),
        BUCKET_MAP,
    )
    assert res_no_hold["status"] == "WATCH"
    assert "HOLDINGS_MISSING" in res_no_hold["flags"]

    # Missing held asset returns -> WATCH / LOAO_ASSET_RETURNS_MISSING (not silent 0.0)
    hold_gold = _const_holdings(dates, {"518880.SH": 0.80, "510300.SH": 0.20})
    asset_missing_gold = pd.DataFrame({"510300.SH": 0.0005}, index=dates)
    res_missing_asset = evaluate_g4_counterfactual(
        daily_tz,
        hold_gold,
        asset_missing_gold,
        BUCKET_MAP,
    )
    assert res_missing_asset["status"] == "WATCH"
    assert "LOAO_ASSET_RETURNS_MISSING" in res_missing_asset["flags"]
    assert res_missing_asset["loao"]["buckets"]["GOLD"]["status"] == "MISSING_ASSET_RETURNS"

    # +/-inf returns -> BLOCKED / INVALID_RETURNS
    inf_daily = daily_tz.copy()
    inf_daily.loc[5, "net_return"] = np.inf
    res_inf = evaluate_g4_counterfactual(inf_daily, hold_gold, asset_missing_gold, BUCKET_MAP)
    assert res_inf["status"] == "BLOCKED"
    assert "INVALID_RETURNS" in res_inf["flags"]

    # Negative long-bond weight clamped to 0.0; partial spike year divides by len(shock_positions)
    bw_neg = pd.DataFrame({"CN_LONG_BOND": -0.5}, index=dates)
    shocked_neg = apply_low_rate_haircut(
        daily_tz, bw_neg, bond_haircut_bps=-200.0, inject_rate_spike=True, rate_spike_bps=80.0
    )
    assert float(shocked_neg["haircut_drift_adj"].sum()) == pytest.approx(0.0)
    assert float(shocked_neg["rate_spike_adj"].sum()) == pytest.approx(0.0)

    bw_pos = pd.DataFrame({"CN_LONG_BOND": 1.0}, index=dates)
    shocked_partial = apply_low_rate_haircut(
        daily_tz,
        bw_pos,
        bond_haircut_bps=0.0,
        cash_haircut_bps=0.0,
        inject_rate_spike=True,
        rate_spike_bps=80.0,
        rate_spike_days=60,
        bond_duration=7.5,
    )
    assert float(shocked_partial["rate_spike_adj"].sum()) == pytest.approx(
        -7.5 * (80.0 / 10000.0), rel=1e-9
    )
