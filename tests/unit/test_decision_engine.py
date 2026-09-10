from __future__ import annotations

import pandas as pd

from etf_strategy_admission.decision.engine import build_decision_table


def _board() -> dict[str, pd.DataFrame]:
    identity = {"strategy_id": ["demo"], "strategy_version": ["v1"]}
    return {
        "single": pd.DataFrame(
            {
                **identity,
                "evidence_status": ["ok"],
                "requested_role": ["Core"],
            }
        ),
        "period": pd.DataFrame(
            {
                "strategy_id": ["demo", "demo"],
                "strategy_version": ["v1", "v1"],
                "period_label": ["validation", "lockbox"],
            }
        ),
        "execution": pd.DataFrame({**identity, "fill_ratio": [1.0], "capacity_status": ["ok"]}),
        "exposure": pd.DataFrame(identity),
        "engineering": pd.DataFrame(
            {
                **identity,
                "engineering_status": ["PASS"],
                "data_status": ["PASS"],
                "equivalence_status": ["pending"],
                "source_evidence_id": ["source_1"],
            }
        ),
        "census": pd.DataFrame(
            {
                **identity,
                "trial_census_status": ["complete"],
            }
        ),
    }


def test_pending_source_equivalence_never_promotes() -> None:
    boards = _board()
    result = build_decision_table(
        single_strategy_board=boards["single"],
        period_board=boards["period"],
        execution_board=boards["execution"],
        exposure_board=boards["exposure"],
        engineering_board=boards["engineering"],
        trial_census_board=boards["census"],
        lockbox_available=True,
    )
    assert result.iloc[0]["admission_decision"] == "Watch"
    assert "source_equivalence_pending" in result.iloc[0]["defect_tags"]


def test_rejected_source_equivalence_is_data_blocked() -> None:
    boards = _board()
    boards["engineering"].loc[0, "equivalence_status"] = "rejected"
    result = build_decision_table(
        single_strategy_board=boards["single"],
        period_board=boards["period"],
        execution_board=boards["execution"],
        exposure_board=boards["exposure"],
        engineering_board=boards["engineering"],
        trial_census_board=boards["census"],
        lockbox_available=True,
    )
    assert result.iloc[0]["admission_decision"] == "DataBlocked"
    assert result.iloc[0]["hard_block_codes"] == "source_equivalence_rejected"
