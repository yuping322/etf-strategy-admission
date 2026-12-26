from __future__ import annotations

import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.decision.engine import build_decision_table
from etf_strategy_admission.taxonomy import classify_card
from tests.strategy_lab_support import strategy_bundle_dir


@pytest.mark.requires_strategy_lab
def test_existing_cards_map_to_distinct_evaluation_profiles() -> None:
    cases = {
        strategy_bundle_dir("etf_momentum_classic") / "strategy.yaml": "trend_rotation",
        strategy_bundle_dir("etf_momentum_rsrs") / "strategy.yaml": "timing_overlay",
        strategy_bundle_dir("etf_bbi_broad") / "strategy.yaml": "timing_overlay",
        strategy_bundle_dir("etf_epo_lowcorr") / "strategy.yaml": "diversifier",
        strategy_bundle_dir("etf_premium_discount") / "strategy.yaml": "relative_value",
    }
    for path, expected in cases.items():
        assert classify_card(load_card(path).raw).profile_id == expected


def test_unknown_family_fails_closed() -> None:
    with pytest.raises(ValueError, match="unsupported strategy family"):
        classify_card({"family": "opaque_new_family", "signal_definition": {}})


def test_decision_requires_profile_specific_review_board() -> None:
    identity = {"strategy_id": ["overlay"], "strategy_version": ["v1"]}
    result = build_decision_table(
        single_strategy_board=pd.DataFrame(
            {**identity, "evidence_status": ["ok"], "requested_role": ["Overlay"]}
        ),
        period_board=pd.DataFrame(
            {
                "strategy_id": ["overlay", "overlay"],
                "strategy_version": ["v1", "v1"],
                "period_label": ["validation", "lockbox"],
            }
        ),
        execution_board=pd.DataFrame({**identity, "fill_ratio": [1.0]}),
        exposure_board=pd.DataFrame(identity),
        engineering_board=pd.DataFrame(
            {
                **identity,
                "engineering_status": ["PASS"],
                "equivalence_status": ["verified"],
                "evaluation_profile": ["timing_overlay"],
                "evaluation_profile_version": ["v1"],
                "required_review_boards": ["execution;exposure;gate;regime"],
            }
        ),
        trial_census_board=pd.DataFrame({**identity, "trial_census_status": ["complete"]}),
        lockbox_available=True,
    )
    row = result.iloc[0]
    assert row["evaluation_profile"] == "timing_overlay"
    assert row["admission_decision"] == "Watch"
    assert "evaluation_gate_missing" in row["defect_tags"]
    assert "evaluation_regime_missing" in row["defect_tags"]
