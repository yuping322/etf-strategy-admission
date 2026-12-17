"""
Regression tests for C6 admission engine, intent validation, review boards, and periodic review
fixes.
"""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.decision.engine import build_decision_table, decide
from etf_strategy_admission.decision.upstream_adapter import to_upstream_admission_decision
from etf_strategy_admission.intent.validation import validate_intents
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.periodic import (
    review_forward_periodically,
    review_strategy_periodically,
)
from etf_strategy_admission.review.boards import _exposure_metrics, period_board
from etf_strategy_admission.review.etf import (
    cross_border_stale_board,
    gate_counterfactual_board,
    premium_discount_board,
    product_quality_board,
    regime_review_board,
)
from etf_strategy_admission.review.metrics import max_drawdown, metrics
from etf_strategy_admission.review.overfitting import deflated_sharpe_ratio, trial_census
from etf_strategy_admission.review.portfolio import combo_marginal, pnl_overlap
from etf_strategy_admission.rules import (
    aggregate_rule_results,
    compile_evaluation_rule_board,
    load_rules,
)
from etf_strategy_admission.runtime_spec import RuntimeSpec
from etf_strategy_admission.trial_artifacts import build_trial_census_artifact


def _make_runtime(**overrides: object) -> RuntimeSpec:
    base: dict[str, object] = {
        "strategy_id": "strat_a",
        "strategy_version": "v1",
        "card_sha256": "c1",
        "family": "trend_rotation",
        "role": "Core",
        "allocation": 0.1,
        "profile_id": "p1",
        "primary_execution_model": "next_open",
        "allowed_execution_models": frozenset({"next_open"}),
        "max_portfolio_weight": 1.0,
        "max_single_etf_weight": 0.5,
        "max_sleeve_weight": 1.0,
        "max_underlying_weight": 1.0,
        "risk_budget_hash": "rb1",
        "mode": "admission",
        "signal_config": {},
        "universe_config": {},
        "max_monthly_turnover": None,
    }
    base.update(overrides)
    return RuntimeSpec(**base)  # type: ignore[arg-type]


def _make_context(as_of: str = "2026-01-05") -> DecisionContext:
    return DecisionContext(
        run_id="r1",
        as_of_date=pd.Timestamp(as_of).date(),
        known_cutoff=datetime(2026, 1, 5, 15, 0),
        decision_at=datetime(2026, 1, 5, 15, 30),
        effective_from=datetime(2026, 1, 6, 9, 30),
        mode="admission",
        data_snapshot_id="snap1",
    )


def _make_instruments() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CG1",
            },
            {
                "security_code": "510500.SH",
                "listing_date": "2015-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad",
                "tracking_index_id": "CSI500",
                "clone_group_id": "CG2",
            },
        ]
    )


def _make_intent_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "strategy_id": "strat_a",
        "strategy_version": "v1",
        "intent_id": "intent_1",
        "as_of_date": "2026-01-05",
        "known_at": "2026-01-05 15:00:00+08:00",
        "decision_at": "2026-01-05 15:30:00+08:00",
        "effective_from": "2026-01-06 09:30:00+08:00",
        "signal_instance": "close",
        "security_code": "510300.SH",
        "asset_type": "etf",
        "target_weight": 0.4,
        "exposure_multiplier": 1.0,
        "gate_state": "RISK_ON",
        "sleeve": "broad",
        "tracking_index_id": "CSI300",
        "clone_group_id": "CG1",
        "reason_code": "rebalance",
        "gate_id": "g1",
        "gate_version": "v1",
        "rank_pct": 0.9,
        "rebalance_reason": "scheduled",
        "run_id": "r1",
        "schema_version": "target_portfolio_intent/1.0",
        "score": 1.0,
        "score_raw": 1.0,
        "source_artifact": "art",
        "source_fingerprint": "fp",
        "source_quality": "ok",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# 1. intent/validation.py
# ---------------------------------------------------------------------------


def test_f1_1_mixed_tz_pit_leak_is_caught() -> None:
    """Naive timestamps are localized to Asia/Shanghai before UTC conversion."""
    # known_at = 15:30+08:00 (07:30 UTC), decision_at = naive 10:00 (02:00 UTC) -> 5.5h PIT leak!
    intents = pd.DataFrame(
        [
            _make_intent_row(
                known_at="2026-01-05 15:30:00+08:00",
                decision_at="2026-01-05 10:00:00",
                effective_from="2026-01-06 09:30:00",
            )
        ]
    )
    res = validate_intents(
        intents,
        runtime=_make_runtime(),
        context=_make_context(),
        instruments=_make_instruments(),
    )
    assert "PIT_LEAK" in set(res.rejected["rule_id"])
    assert res.valid.empty


def test_f1_1_shanghai_listing_and_delisting_date_comparison() -> None:
    """listing_date/delisting_date normalize to Asia/Shanghai dates before comparing as_of_date."""
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                # Listed at 09:30 Shanghai on as_of_date -> valid on 2026-01-05
                "listing_date": "2026-01-05 09:30:00+08:00",
                "delisting_date": None,
                "asset_type": "etf",
            },
            {
                "security_code": "510500.SH",
                # Delisted at 2026-01-04 16:00Z = 2026-01-05 00:00+08:00 -> delisted on 2026-01-05
                "listing_date": "2020-01-01",
                "delisting_date": "2026-01-04 16:00:00Z",
                "asset_type": "etf",
            },
        ]
    )
    intents = pd.DataFrame(
        [
            _make_intent_row(intent_id="i_ok", security_code="510300.SH", target_weight=0.4),
            _make_intent_row(intent_id="i_del", security_code="510500.SH", target_weight=0.4),
        ]
    )
    res = validate_intents(
        intents,
        runtime=_make_runtime(),
        context=_make_context("2026-01-05"),
        instruments=instruments,
    )
    assert list(res.valid["intent_id"]) == ["i_ok"]
    assert "DELISTED" in set(res.rejected["rule_id"])
    assert "NOT_LISTED" not in set(res.rejected["rule_id"])


def test_f2_3_nan_intent_id_rejected_and_groupby_dropna_false() -> None:
    """NaN/empty intent_id is rejected and cannot bypass weight sum check."""
    intents = pd.DataFrame(
        [
            _make_intent_row(intent_id=np.nan, security_code="510300.SH", target_weight=0.7),
            _make_intent_row(intent_id=np.nan, security_code="510500.SH", target_weight=0.7),
        ],
        index=[10, 20],
    )
    res = validate_intents(
        intents,
        runtime=_make_runtime(max_single_etf_weight=1.0),
        context=_make_context(),
        instruments=_make_instruments(),
    )
    rules = set(res.rejected["rule_id"])
    assert "INVALID_INTENT_ID" in rules
    assert "WEIGHT_SUM_EXCEEDED" in rules
    assert res.valid.empty


def test_intent_cascade_rejects_sibling_rows_and_checks_effective_weight() -> None:
    """Critical error on one row cascades to whole intent_id; effective_weight enforces cap."""
    intents = pd.DataFrame(
        [
            # intent_bad: row 0 valid, row 1 UNKNOWN_ETF -> both must be rejected
            _make_intent_row(intent_id="intent_bad", security_code="510300.SH", target_weight=0.3),
            _make_intent_row(
                intent_id="intent_bad",
                security_code="999999.SH",
                target_weight=0.2,
                clone_group_id="CG2",
            ),
            # intent_good: target_weight=0.4 * exposure_multiplier=0.5 = 0.2 <= max_single=0.3
            _make_intent_row(
                intent_id="intent_good",
                security_code="510300.SH",
                target_weight=0.4,
                exposure_multiplier=0.5,
            ),
            # intent_over: target_weight=0.8 * exposure_multiplier=0.5 = 0.4 > max_single=0.3
            _make_intent_row(
                intent_id="intent_over",
                security_code="510500.SH",
                target_weight=0.8,
                exposure_multiplier=0.5,
            ),
        ],
        index=[5, 9, 12, 15],
    )
    res = validate_intents(
        intents,
        runtime=_make_runtime(max_single_etf_weight=0.3),
        context=_make_context(),
        instruments=_make_instruments(),
    )
    assert list(res.valid["intent_id"]) == ["intent_good"]
    assert "INTENT_CASCADE_REJECTED" in set(res.rejected["rule_id"])
    assert "SINGLE_WEIGHT_EXCEEDED" in set(res.rejected["rule_id"])


# ---------------------------------------------------------------------------
# 2. rules.py & decision/
# ---------------------------------------------------------------------------


def test_rules_path_traversal_and_fail_closed_aggregation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="path traversal"):
        load_rules(tmp_path, rule_set_id="../../etc/passwd")
    assert aggregate_rule_results([]) == "DataBlocked"
    assert aggregate_rule_results([np.nan, ""]) == "DataBlocked"


def test_rules_unknown_family_full_scan_and_no_excess_fallback() -> None:
    # Unknown/NaN family must compile a BLOCKED rule -> DataBlocked
    single = pd.DataFrame(
        [{"strategy_id": "s1", "strategy_version": "v1", "evidence_status": "ok"}]
    )
    eng = pd.DataFrame(
        [
            {
                "strategy_id": "s1",
                "strategy_version": "v1",
                "evaluation_profile": np.nan,
                "engineering_status": "PASS",
                "data_status": "PASS",
                "equivalence_status": "verified",
            }
        ]
    )
    compiled = compile_evaluation_rule_board(
        single_board=single,
        period_board=pd.DataFrame(),
        execution_board=pd.DataFrame(),
        engineering_board=eng,
    )
    assert "unknown_evaluation_profile" in set(compiled["rule_id"])
    assert aggregate_rule_results(compiled["result"]) == "DataBlocked"

    # Full-table scan on engineering & product_quality + no annual_excess_return -> annual_return
    # fallback
    eng_multi = pd.DataFrame(
        [
            {
                "strategy_id": "s2",
                "strategy_version": "v1",
                "evaluation_profile": "trend_rotation",
                "engineering_status": "PASS",
                "data_status": "PASS",
                "equivalence_status": "verified",
            },
            {
                "strategy_id": "s2",
                "strategy_version": "v1",
                "evaluation_profile": "trend_rotation",
                "engineering_status": "FAILED",
                "data_status": "PASS",
                "equivalence_status": "verified",
            },
        ]
    )
    periods_no_excess = pd.DataFrame(
        [
            {
                "strategy_id": "s2",
                "strategy_version": "v1",
                "period_label": "validation",
                "n_observations": 200,
                "annual_return": 0.25,
            }
        ]
    )
    pq_multi = pd.DataFrame(
        [
            {
                "strategy_id": "s2",
                "strategy_version": "v1",
                "product_type": "commodity",
                "tracking_index_status": "not_applicable",
                "tracking_error": np.nan,
                "selected_exposure": 0.5,
                "evidence_status": "ok",
            },
            {
                "strategy_id": "s2",
                "strategy_version": "v1",
                "product_type": "domestic_equity",
                "tracking_index_status": "required",
                "tracking_error": 0.25,
                "selected_exposure": 0.5,
                "evidence_status": "ok",
            },
        ]
    )
    compiled2 = compile_evaluation_rule_board(
        single_board=pd.DataFrame(
            [{"strategy_id": "s2", "strategy_version": "v1", "evidence_status": "ok"}]
        ),
        period_board=periods_no_excess,
        execution_board=pd.DataFrame(),
        engineering_board=eng_multi,
        product_quality_board=pq_multi,
    )
    eng_rule = compiled2.loc[compiled2["rule_id"].eq("engineering_contract"), "result"].iloc[0]
    assert eng_rule == "BLOCKED"
    pq_rule = compiled2.loc[compiled2["rule_id"].eq("product_quality"), "result"].iloc[0]
    assert pq_rule == "REJECT"
    val_excess = compiled2.loc[compiled2["rule_id"].eq("validation_excess"), "result"].iloc[0]
    assert val_excess == "INSUFFICIENT"


def test_decision_engine_full_scan_and_f2_5_capacity_status() -> None:
    # decide() scans all rows
    multi_single = pd.DataFrame(
        [
            {"n_observations": 100, "max_capital_usage": 0.9},
            {"n_observations": 100, "max_capital_usage": 1.2},
        ]
    )
    res = decide(
        strategy_id="s1",
        strategy_version="v1",
        engineering_status="PASS",
        single_board=multi_single,
        lockbox_available=True,
        equivalence_status="verified",
    )
    assert res.decision == "Watch"
    assert "capital_usage_exceeded" in res.reasons

    # F2-5: capacity_status reflects capacity_status_failed and data_missing
    ident = {"strategy_id": ["s1"], "strategy_version": ["v1"]}
    base_single = pd.DataFrame({**ident, "evidence_status": ["ok"]})
    base_eng = pd.DataFrame(
        {
            **ident,
            "engineering_status": ["PASS"],
            "data_status": ["PASS"],
            "equivalence_status": ["verified"],
        }
    )
    t_failed = build_decision_table(
        single_strategy_board=base_single,
        execution_board=pd.DataFrame({**ident, "fill_ratio": [0.9], "capacity_status": ["failed"]}),
        engineering_board=base_eng,
    )
    assert t_failed.iloc[0]["capacity_status"] == "failed"
    assert "capacity_status_failed" in t_failed.iloc[0]["defect_tags"]

    t_missing = build_decision_table(
        single_strategy_board=base_single,
        execution_board=pd.DataFrame(
            {**ident, "fill_ratio": [0.9], "capacity_status": ["data_missing"]}
        ),
        engineering_board=base_eng,
    )
    assert t_missing.iloc[0]["capacity_status"] == "data_missing"
    assert "capacity_data_missing" in t_missing.iloc[0]["defect_tags"]

    # Empty v2 evaluation_rule_board fails closed to DataBlocked
    t_empty_v2 = build_decision_table(
        single_strategy_board=base_single,
        engineering_board=base_eng,
        evaluation_rule_board=pd.DataFrame(),
    )
    assert t_empty_v2.iloc[0]["admission_decision"] == "DataBlocked"


def test_upstream_adapter_maps_watch_and_data_blocked() -> None:
    watch_payload = to_upstream_admission_decision(
        strategy_id="s1",
        strategy_version="v1",
        verdict="Watch",
        lifecycle_status="paper",
        decision_run_id="r1",
        evidence_digests={"bundle": "abc"},
    )
    assert watch_payload["verdict"] == "Hold"

    blocked_payload = to_upstream_admission_decision(
        strategy_id="s1",
        strategy_version="v1",
        verdict="DataBlocked",
        lifecycle_status="paper",
        decision_run_id="r1",
        evidence_digests={"bundle": "abc"},
        hard_blocks=["data_missing"],
    )
    assert blocked_payload["verdict"] == "Block"


# ---------------------------------------------------------------------------
# 3. review/ & trial_artifacts.py
# ---------------------------------------------------------------------------


def test_metrics_max_drawdown_initial_nav_bust_and_sortino() -> None:
    # Day-1 loss from initial 1.0 must be captured
    assert max_drawdown(pd.Series([0.8, 0.85])) == pytest.approx(-0.2)
    # Bust (<= 0) returns -1.0
    assert max_drawdown(pd.Series([1.1, 0.0])) == -1.0
    assert max_drawdown(pd.Series([0.0, 0.0])) == -1.0
    assert max_drawdown(pd.Series([-0.1])) == -1.0

    # Constant negative returns have non-zero downside deviation centered at 0
    m = metrics(pd.DataFrame({"net_return": [-0.01, -0.01, -0.01, -0.01]}))
    assert m["sortino"] < 0.0
    assert m["max_drawdown"] < 0.0


def test_f2_2_period_board_empty_slice_and_negative_excess_nav() -> None:
    daily = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-01-05", "2026-01-06"]),
            "net_return": [-0.5, -0.5],
            "full_benchmark_excess": [-1.2, 0.0],
        }
    )
    board = period_board(
        daily,
        periods={
            "empty_window": ("2025-01-01", "2025-01-10"),
            "bust_window": ("2026-01-01", "2026-01-10"),
        },
    )
    empty_row = board.loc[board["period_label"].eq("empty_window")].iloc[0]
    assert empty_row["evidence_status"] == "data_missing"
    assert math.isnan(float(empty_row["annual_excess_return"]))

    bust_row = board.loc[board["period_label"].eq("bust_window")].iloc[0]
    assert bust_row["annual_excess_return"] == -1.0


def test_f2_4_exposure_metrics_dropna_false_and_empty_fallback() -> None:
    holdings = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-01-05"),
                "actual_weight": 0.6,
                "clone_group_id": np.nan,
                "tracking_index_id": np.nan,
                "sleeve": np.nan,
            }
        ]
    )
    exp = _exposure_metrics(holdings)
    assert exp["clone_concentration"] == pytest.approx(0.6)
    assert exp["index_concentration"] == pytest.approx(0.6)
    assert exp["sleeve_concentration"] == pytest.approx(0.6)


def test_f1_4_cross_border_strict_bool_parsing() -> None:
    prices = pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-02", periods=3, freq="B"),
            "security_code": ["510300.SH"] * 3,
            "close": [1.0, 1.0, 1.0],
        }
    )
    instruments = pd.DataFrame(
        {
            "security_code": ["510300.SH", "510500.SH", "510880.SH"],
            "cross_border": ["false", "0", np.nan],
        }
    )
    board = cross_border_stale_board(prices, instruments, None)
    assert board.iloc[0]["evidence_status"] == "not_applicable"


def test_f2_8_trade_date_normalization_and_merge_validation() -> None:
    d_str = pd.DataFrame(
        {
            "trade_date": ["2026-01-05 15:00:00", "2026-01-06 15:00:00"],
            "net_return": [0.01, -0.02],
        }
    )
    d_ts = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-01-05", "2026-01-06"]),
            "net_return": [0.02, -0.01],
        }
    )
    assert pnl_overlap(d_str, d_ts)["evidence_status"] == "ok"
    assert combo_marginal(d_str, d_ts)["evidence_status"] == "ok"
    assert gate_counterfactual_board(d_str, always_on_daily=d_ts).iloc[0]["evidence_status"] == "ok"
    regime = pd.DataFrame(
        {
            "trade_date": ["2026-01-05", "2026-01-06"],
            "regime": ["bull", "bear"],
        }
    )
    assert regime_review_board(d_str, regime).iloc[0]["evidence_status"] == "ok"

    # Duplicate trade_date must raise MergeError via validate=
    d_dup = pd.DataFrame(
        {
            "trade_date": ["2026-01-05", "2026-01-05"],
            "net_return": [0.01, 0.02],
        }
    )
    with pytest.raises(pd.errors.MergeError):
        pnl_overlap(d_dup, d_ts)
    with pytest.raises(pd.errors.MergeError):
        combo_marginal(d_dup, d_ts)
    with pytest.raises(pd.errors.MergeError):
        gate_counterfactual_board(d_dup, always_on_daily=d_ts)
    dup_regime = pd.DataFrame(
        {"trade_date": ["2026-01-05", "2026-01-05"], "regime": ["bull", "bear"]}
    )
    with pytest.raises(pd.errors.MergeError):
        regime_review_board(d_ts, dup_regime)


def test_premium_discount_and_product_quality_missing_not_ok() -> None:
    empty_pd = pd.DataFrame(columns=["security_code", "trade_date", "close", "nav"])
    assert premium_discount_board(empty_pd).iloc[0]["evidence_status"] == "data_missing"

    partial_nan_close = pd.DataFrame(
        {
            "security_code": ["510300.SH"] * 3,
            "trade_date": pd.date_range("2026-01-02", periods=3, freq="B"),
            "close": [4.0, np.nan, 4.1],
            "nav": [4.0, 4.0, 4.0],
        }
    )
    assert premium_discount_board(partial_nan_close).iloc[0]["evidence_status"] == "data_missing"

    # Unmatched instrument in left merge must NOT become "ok"
    instruments = pd.DataFrame({"security_code": ["510300.SH", "510500.SH"]})
    tracking = pd.DataFrame(
        [{"security_code": "510300.SH", "tracking_error": 0.01, "evidence_status": "ok"}]
    )
    premium = pd.DataFrame(
        [{"security_code": "510300.SH", "mean_premium_discount": 0.0, "evidence_status": "ok"}]
    )
    stale = pd.DataFrame(
        [{"security_code": "510300.SH", "stale_ratio": 0.0, "evidence_status": "ok"}]
    )
    pq = product_quality_board(instruments, tracking=tracking, premium=premium, stale=stale)
    status_by_code = dict(zip(pq["security_code"], pq["evidence_status"], strict=True))
    assert status_by_code["510300.SH"] == "ok"
    assert status_by_code["510500.SH"] == "data_missing"


def test_overfitting_dsr_observations_and_all_nan_trial_id(tmp_path: Path) -> None:
    # All-NaN trial_id must NOT be marked populated
    nan_trials = pd.DataFrame({"trial_id": [np.nan, "", "  "], "p_value": [0.01, 0.02, 0.03]})
    census_nan = trial_census(nan_trials, observed_sharpe=1.5, observations=252)
    assert census_nan["trial_census_status"] == "missing"
    assert census_nan["trial_count_total"] == 0
    with pytest.raises(ValueError, match="non-empty trial_id"):
        build_trial_census_artifact(
            nan_trials,
            output_root=tmp_path,
            run_id="r_nan",
            strategy_id="s1",
            strategy_version="v1",
            source_evidence_id="ev1",
        )

    # DSR must use explicit T (observations), never len(trials)
    trials = pd.DataFrame({"trial_id": ["t1", "t2", "t3"], "p_value": [0.01, 0.2, 0.5]})
    no_obs = trial_census(trials, observed_sharpe=2.0)
    assert no_obs["dsr_status"] == "insufficient_sample"
    assert math.isnan(float(no_obs["dsr"]))

    with_obs = trial_census(trials, observed_sharpe=2.0, observations=252)
    expected = deflated_sharpe_ratio(2.0, trial_count=3, observations=252)
    assert with_obs["dsr_status"] == "proxy"
    assert with_obs["dsr"] == pytest.approx(expected["dsr"])


# ---------------------------------------------------------------------------
# 4. periodic.py
# ---------------------------------------------------------------------------


def test_f1_3_periodic_strict_bool_and_early_circuit_breaker() -> None:
    # String "false" and NaN in valid_forward_session / data_valid must be False
    daily = pd.DataFrame(
        {
            "valid_forward_session": ["true", "false", np.nan, "0", True],
            "data_valid": ["true", "false", np.nan, "0", True],
            "net_return": [0.01, 0.01, 0.01, 0.01, 0.01],
            "fill_ratio": [1.0] * 5,
        }
    )
    res = review_forward_periodically(daily, strategy_id="s1", strategy_version="v1")
    assert res.board.loc[0, "valid_forward_sessions"] == 2
    assert res.board.loc[0, "data_validity"] == pytest.approx(0.4)

    # Early drawdown kill (< 20 sessions) must trigger Kill, not InsufficientSample
    early_bust = pd.DataFrame(
        {
            "valid_forward_session": [True] * 5,
            "data_valid": [True] * 5,
            "net_return": [0.0, 0.0, 0.0, 0.0, -0.45],
            "fill_ratio": [1.0] * 5,
        }
    )
    res_kill = review_forward_periodically(early_bust, strategy_id="s1", strategy_version="v1")
    assert res_kill.recommendation == "Kill"

    # Early P0 incident (< 20 sessions) must trigger Watch, not InsufficientSample
    early_p0 = pd.DataFrame(
        {
            "valid_forward_session": [True] * 5,
            "data_valid": [True] * 5,
            "net_return": [0.001] * 5,
            "fill_ratio": [1.0] * 5,
            "incident_code": ["", "", "", "", "P0_DATA_CORRUPTION"],
        }
    )
    res_p0 = review_forward_periodically(early_p0, strategy_id="s1", strategy_version="v1")
    assert res_p0.recommendation == "Watch"
    assert "unresolved_p0_incident" in res_p0.reasons


def test_periodic_retain_status_never_overwrites_kill() -> None:
    daily_kill = pd.DataFrame(
        {
            "valid_forward_session": [True] * 60,
            "data_valid": [True] * 60,
            "net_return": [0.0] * 59 + [-0.45],
            "fill_ratio": [1.0] * 60,
        }
    )
    res_fwd = review_forward_periodically(
        daily_kill,
        strategy_id="s1",
        strategy_version="v1",
        previous_status="degrade",
    )
    assert res_fwd.recommendation == "Kill"

    res_strat = review_strategy_periodically(
        daily_kill,
        strategy_id="s1",
        strategy_version="v1",
        previous_status="degrade",
    )
    assert res_strat.recommendation == "Kill"
