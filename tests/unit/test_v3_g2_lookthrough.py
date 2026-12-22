"""Unit tests for Gate G2: full-history look-through overlap matrix."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.review.lookthrough import (
    evaluate_g2_lookthrough,
    map_weights_to_buckets,
    time_averaged_overlap,
)
from etf_strategy_admission.review.portfolio import weight_overlap

BUCKET_MAP = {
    "511010.SH": "CN_LONG_BOND",
    "518880.SH": "GOLD",
    "513100.SH": "US_CROSS_BORDER",
    "159980.SZ": "COMMODITY_NON_GOLD",
    "510300.SH": "CN_EQUITY_BROAD",
    "511880.SH": "CN_CASH_SHORT_BOND",
}

CLONE_MAP = {
    "511010.SH": "TREASURY_5Y",
    "518880.SH": "GOLD",
    "513100.SH": "NASDAQ100",
    "159980.SZ": "NONFERROUS_FUTURES",
    "510300.SH": "CSI300",
    "511880.SH": "MONEY_MARKET",
}


def test_map_weights_to_buckets_handles_unmapped_as_other() -> None:
    holdings = pd.DataFrame(
        {
            "trade_date": ["2024-01-02", "2024-01-02", "2024-01-02"],
            "security_code": ["511010.SH", "518880.SH", "UNKNOWN.SH"],
            "actual_weight": [0.5, 0.3, 0.2],
        }
    )
    wide = map_weights_to_buckets(holdings, BUCKET_MAP)
    assert wide.loc[pd.Timestamp("2024-01-02"), "CN_LONG_BOND"] == pytest.approx(0.5)
    assert wide.loc[pd.Timestamp("2024-01-02"), "GOLD"] == pytest.approx(0.3)
    assert wide.loc[pd.Timestamp("2024-01-02"), "OTHER"] == pytest.approx(0.2)


def test_fake_diversification_latest_day_zero_but_full_history_high_rejected() -> None:
    dates = pd.bdate_range("2024-01-02", periods=100)
    # Core holds 100% CN_LONG_BOND all 100 days
    core_hold = pd.DataFrame(
        {"trade_date": dates, "security_code": "511010.SH", "actual_weight": 1.0}
    )
    # Candidate holds 100% CN_LONG_BOND for 99 days, then switches to 159980.SZ on final day
    cand_codes = ["511010.SH"] * 99 + ["159980.SZ"]
    cand_hold = pd.DataFrame(
        {"trade_date": dates, "security_code": cand_codes, "actual_weight": 1.0}
    )

    # Legacy latest-day overlap misses the 99% full-history overlap completely
    assert weight_overlap(cand_hold, core_hold) == pytest.approx(0.0)

    res = evaluate_g2_lookthrough(
        candidate_holdings=cand_hold,
        core_holdings_by_id={"core_bond": core_hold},
        core_daily_returns=None,
        bucket_map=BUCKET_MAP,
        clone_group_map=CLONE_MAP,
    )
    assert res["status"] == "REJECT"
    assert "TIME_AVG_OVERLAP_REJECT" in res["flags"]
    assert res["metrics"]["max_time_avg_overlap"] == pytest.approx(0.99, abs=1e-6)


def test_stress_window_crowding_triggers_reject() -> None:
    dates = pd.bdate_range("2024-01-02", periods=60)
    # Core drops sharply on days 20..39 (drawdown <= -2%), recovers otherwise
    core_rets = np.full(60, 0.001, dtype=float)
    core_rets[20:30] = -0.01  # deep drawdown
    core_rets[30:40] = 0.012  # recovers back to peak by day 40
    core_daily = pd.DataFrame({"trade_date": dates, "core_1": core_rets})

    # Core holds 100% GOLD always
    core_hold = pd.DataFrame(
        {"trade_date": dates, "security_code": "518880.SH", "actual_weight": 1.0}
    )
    # Candidate holds COMMODITY_NON_GOLD in calm days (0% overlap),
    # but flees into 100% GOLD during core drawdown days (20..39)
    cand_codes = ["159980.SZ"] * 20 + ["518880.SH"] * 20 + ["159980.SZ"] * 20
    cand_hold = pd.DataFrame(
        {"trade_date": dates, "security_code": cand_codes, "actual_weight": 1.0}
    )

    res = evaluate_g2_lookthrough(
        candidate_holdings=cand_hold,
        core_holdings_by_id={"core_1": core_hold},
        core_daily_returns=core_daily,
        bucket_map=BUCKET_MAP,
        clone_group_map=CLONE_MAP,
    )
    assert res["status"] == "REJECT"
    assert "STRESS_OVERLAP_REJECT" in res["flags"]
    assert float(res["metrics"]["max_stress_overlap"]) >= 0.70


def test_crowded_tailwind_exposure_flag_and_orthogonal_pass() -> None:
    dates = pd.bdate_range("2024-01-02", periods=50)
    core_hold = pd.DataFrame(
        {"trade_date": dates, "security_code": "510300.SH", "actual_weight": 1.0}
    )

    # Candidate holds 40% CGB + 40% GOLD + 20% CASH -> 80% in crowded tailwind buckets (>65%)
    crowded_hold = pd.concat(
        [
            pd.DataFrame({"trade_date": dates, "security_code": "511010.SH", "actual_weight": 0.4}),
            pd.DataFrame({"trade_date": dates, "security_code": "518880.SH", "actual_weight": 0.4}),
            pd.DataFrame({"trade_date": dates, "security_code": "511880.SH", "actual_weight": 0.2}),
        ],
        ignore_index=True,
    )
    res_crowded = evaluate_g2_lookthrough(
        candidate_holdings=crowded_hold,
        core_holdings_by_id={"core_eq": core_hold},
        core_daily_returns=None,
        bucket_map=BUCKET_MAP,
    )
    assert res_crowded["status"] == "WATCH"
    assert "CROWDED_TAILWIND_EXPOSURE" in res_crowded["flags"]
    assert res_crowded["metrics"]["crowded_tailwind_avg_weight"] == pytest.approx(0.80)

    # Orthogonal non-gold commodity + cash passes cleanly
    orth_hold = pd.concat(
        [
            pd.DataFrame({"trade_date": dates, "security_code": "159980.SZ", "actual_weight": 0.7}),
            pd.DataFrame({"trade_date": dates, "security_code": "511880.SH", "actual_weight": 0.3}),
        ],
        ignore_index=True,
    )
    res_pass = evaluate_g2_lookthrough(
        candidate_holdings=orth_hold,
        core_holdings_by_id={"core_eq": core_hold},
        core_daily_returns=None,
        bucket_map=BUCKET_MAP,
        clone_group_map=CLONE_MAP,
    )
    assert res_pass["status"] == "PASS"
    assert res_pass["flags"] == []
    assert time_averaged_overlap(
        map_weights_to_buckets(orth_hold, BUCKET_MAP),
        map_weights_to_buckets(core_hold, BUCKET_MAP),
    ) == pytest.approx(0.0)


def test_g2_fail_closed_and_calendar_cash_dilution_and_sanitization() -> None:
    dates = pd.bdate_range("2024-01-02", periods=10)
    cand_hold = pd.DataFrame(
        {"trade_date": dates[:2], "security_code": "511010.SH", "actual_weight": 1.0}
    )

    # Empty core_holdings_by_id fails closed to WATCH
    res_empty_core = evaluate_g2_lookthrough(
        candidate_holdings=cand_hold,
        core_holdings_by_id={},
        core_daily_returns=None,
        bucket_map=BUCKET_MAP,
    )
    assert res_empty_core["status"] == "WATCH"
    assert "DATA_MISSING_CORE_HOLDINGS" in res_empty_core["flags"]

    # Non-overlapping dates fail closed to WATCH
    disjoint_core = pd.DataFrame(
        {
            "trade_date": pd.bdate_range("2023-01-02", periods=5),
            "security_code": "511010.SH",
            "actual_weight": 1.0,
        }
    )
    res_disjoint = evaluate_g2_lookthrough(
        candidate_holdings=cand_hold,
        core_holdings_by_id={"core_old": disjoint_core},
        core_daily_returns=None,
        bucket_map=BUCKET_MAP,
    )
    assert res_disjoint["status"] == "WATCH"
    assert "DATA_NO_ALIGNED_CORE_DATES" in res_disjoint["flags"]

    # Cash-only days diluted via calendar_dates
    core_hold = pd.DataFrame(
        {"trade_date": dates[:2], "security_code": "511010.SH", "actual_weight": 1.0}
    )
    res_cal = evaluate_g2_lookthrough(
        candidate_holdings=cand_hold,
        core_holdings_by_id={"core_bond": core_hold},
        core_daily_returns=None,
        bucket_map=BUCKET_MAP,
        calendar_dates=dates,
    )
    assert res_cal["metrics"]["max_time_avg_overlap"] == pytest.approx(0.20)

    # Sanitize +/-inf and negative weights
    dirty = pd.DataFrame(
        {
            "trade_date": ["2024-01-02", "2024-01-02", "2024-01-02"],
            "security_code": ["511010.SH", "518880.SH", "513100.SH"],
            "actual_weight": [np.inf, -0.5, 0.25],
        }
    )
    wide = map_weights_to_buckets(dirty, BUCKET_MAP)
    assert wide.loc[pd.Timestamp("2024-01-02"), "CN_LONG_BOND"] == pytest.approx(0.0)
    assert wide.loc[pd.Timestamp("2024-01-02"), "GOLD"] == pytest.approx(0.0)
    assert wide.loc[pd.Timestamp("2024-01-02"), "US_CROSS_BORDER"] == pytest.approx(0.25)

    # Empty clone_group_map treated as None; unmapped clone keys fall back to security_code
    hold_u1 = pd.DataFrame(
        {"trade_date": dates[:2], "security_code": "UNMAPPED_A", "actual_weight": 1.0}
    )
    hold_u2 = pd.DataFrame(
        {"trade_date": dates[:2], "security_code": "UNMAPPED_B", "actual_weight": 1.0}
    )
    res_empty_clone = evaluate_g2_lookthrough(
        candidate_holdings=hold_u1,
        core_holdings_by_id={"c": hold_u2},
        core_daily_returns=None,
        bucket_map=BUCKET_MAP,
        clone_group_map={},
    )
    assert res_empty_clone["metrics"]["max_clone_group_time_avg_overlap"] is None
    res_partial_clone = evaluate_g2_lookthrough(
        candidate_holdings=hold_u1,
        core_holdings_by_id={"c": hold_u2},
        core_daily_returns=None,
        bucket_map={"UNMAPPED_A": "CN_EQUITY_BROAD", "UNMAPPED_B": "CN_EQUITY_SECTOR"},
        clone_group_map=CLONE_MAP,
    )
    assert res_partial_clone["metrics"]["max_clone_group_time_avg_overlap"] == pytest.approx(0.0)
