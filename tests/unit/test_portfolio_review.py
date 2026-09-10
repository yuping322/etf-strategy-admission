from __future__ import annotations

import pandas as pd
import pytest

from etf_strategy_admission.decision import build_decision_table
from etf_strategy_admission.review import (
    combo_marginal,
    pnl_overlap,
    tracking_error_board,
    weight_overlap,
)
from etf_strategy_admission.runner import (
    _merge_nav_iopv,
    _normalize_regime_daily,
    _tracking_not_applicable_codes,
)


def _daily(values: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-01", periods=len(values), freq="B"),
            "net_return": values,
        }
    )


def test_overlap_and_combo_are_deterministic() -> None:
    holdings = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-01-02")] * 2,
            "security_code": ["A", "B"],
            "actual_weight": [0.6, 0.4],
        }
    )
    other = holdings.assign(actual_weight=[0.2, 0.8])
    assert weight_overlap(holdings, other) == pytest.approx(0.6)
    overlap = pnl_overlap(_daily([0.01, -0.02]), _daily([0.02, -0.01]))
    assert overlap["evidence_status"] == "ok"
    marginal = combo_marginal(_daily([0.01, -0.02]), _daily([0.02, -0.01]))
    assert marginal["evidence_status"] == "ok"


def test_portfolio_review_gaps_reach_decision_table() -> None:
    single = pd.DataFrame(
        [
            {
                "strategy_id": "s",
                "strategy_version": "v1",
                "evidence_status": "ok",
                "n_observations": 20,
                "max_capital_usage": 1.0,
                "requested_role": "Core",
            }
        ]
    )
    periods = pd.DataFrame(
        [
            {"strategy_id": "s", "strategy_version": "v1", "period_label": "validation"},
            {"strategy_id": "s", "strategy_version": "v1", "period_label": "lockbox"},
        ]
    )
    execution = pd.DataFrame(
        [
            {
                "strategy_id": "s",
                "strategy_version": "v1",
                "fill_ratio": 1.0,
                "capacity_status": "ok",
            }
        ]
    )
    exposure = pd.DataFrame([{"strategy_id": "s", "strategy_version": "v1"}])
    engineering = pd.DataFrame(
        [{"strategy_id": "s", "strategy_version": "v1", "engineering_status": "PASS"}]
    )
    census = pd.DataFrame(
        [{"strategy_id": "s", "strategy_version": "v1", "trial_census_status": "complete"}]
    )
    decisions = build_decision_table(
        single_strategy_board=single,
        period_board=periods,
        execution_board=execution,
        exposure_board=exposure,
        engineering_board=engineering,
        trial_census_board=census,
        lockbox_available=True,
        portfolio_review_boards={
            "tracking_error": pd.DataFrame([{"evidence_status": "data_missing"}]),
            "cross_border": pd.DataFrame([{"evidence_status": "not_applicable"}]),
        },
    )
    assert decisions.iloc[0]["admission_decision"] == "Watch"
    assert "tracking_error_review_missing" in decisions.iloc[0]["defect_tags"]


def test_regime_catalog_frame_is_normalized_for_review_only() -> None:
    frame = pd.DataFrame(
        {
            "trade_date": ["2026-01-02", "2026-01-05"],
            "regime_id": ["risk_on", "risk_off"],
            "ignored_source_column": [1, 2],
        }
    )
    normalized = _normalize_regime_daily(frame)
    assert normalized is not None
    assert list(normalized.columns) == ["trade_date", "regime"]
    assert normalized["trade_date"].dtype.kind == "M"
    assert normalized["regime"].tolist() == ["risk_on", "risk_off"]
    assert (
        _normalize_regime_daily(
            pd.DataFrame({"trade_date": ["2026-01-02"], "regime_id": ["risk_on"]})
        )
        is not None
    )
    assert (
        _normalize_regime_daily(
            pd.DataFrame({"trade_date": ["2026-01-02", "2026-01-02"], "regime_id": ["a", "b"]})
        )
        is None
    )


def test_nav_iopv_is_merged_only_for_review() -> None:
    prices = pd.DataFrame(
        {
            "trade_date": ["2026-01-02"],
            "security_code": ["510300.SH"],
            "close": [4.0],
        }
    )
    nav = pd.DataFrame(
        {
            "trade_date": ["2026-01-02"],
            "security_code": ["510300.SH"],
            "nav": [4.2],
            "iopv": [float("nan")],
        }
    )
    merged = _merge_nav_iopv(prices, nav)
    assert merged.loc[0, "close"] == pytest.approx(4.0)
    assert merged.loc[0, "nav"] == pytest.approx(4.2)
    assert "iopv" in merged.columns


def test_tracking_review_preserves_explicit_not_applicable_mapping() -> None:
    dates = pd.date_range("2026-01-02", periods=3, freq="B")
    etf = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["510300.SH"] * 3 + ["518880.SH"] * 3,
            "return": [0.01, 0.0, -0.01, 0.02, 0.0, -0.02],
        }
    )
    benchmark = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": ["510300.SH"] * 3,
            "benchmark_return": [0.01, 0.0, -0.01],
        }
    )
    result = tracking_error_board(etf, benchmark, not_applicable_codes={"518880.SH"})
    assert set(result["evidence_status"]) == {"ok", "not_applicable"}
    instruments = pd.DataFrame(
        {
            "security_code": ["510300.SH", "518880.SH"],
            "tracking_index_code": ["000300.SH", None],
            "tracking_index_status": ["mapped", "not_applicable"],
        }
    )
    assert _tracking_not_applicable_codes(instruments) == {"518880.SH"}
