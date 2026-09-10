from __future__ import annotations

import json

import pandas as pd
import pytest

from etf_strategy_admission.dependency.equivalence import (
    compare_signal_frames,
    verify_equivalence_claim,
    write_equivalence_report,
)


def _signals(weights: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": ["2026-01-02", "2026-01-05"],
            "security_code": ["510300.SH", "512880.SH"],
            "target_weight": weights,
        }
    )


def test_equivalence_report_passes_exact_signal_export(tmp_path) -> None:
    report = compare_signal_frames(
        _signals([0.6, 0.4]),
        _signals([0.6, 0.4]),
        strategy_id="demo",
        strategy_version="v1",
        source_evidence_id="source_1",
    )
    assert report["status"] == "PASS"
    assert report["equivalence_status"] == "candidate"
    path = write_equivalence_report(report, tmp_path / "equivalence.json")
    assert json.loads(path.read_text())["human_review_required"] is True
    assert write_equivalence_report(report, path) == path
    with pytest.raises(ValueError, match="different content"):
        write_equivalence_report({**report, "status": "BLOCK"}, path)


def test_equivalence_report_blocks_signal_drift() -> None:
    report = compare_signal_frames(
        _signals([0.6, 0.4]),
        _signals([1.0, 0.0]),
        strategy_id="demo",
        strategy_version="v1",
        source_evidence_id="source_1",
    )
    assert report["status"] == "BLOCK"
    assert report["extra_signal_count"] == 0
    assert report["weight_mae"] > 1e-8


def test_equivalence_rejects_duplicate_keys() -> None:
    duplicate = pd.DataFrame(
        {
            "trade_date": ["2026-01-02", "2026-01-02"],
            "security_code": ["510300.SH", "510300.SH"],
        }
    )
    with pytest.raises(ValueError, match="duplicate"):
        compare_signal_frames(
            duplicate,
            duplicate.iloc[:1],
            strategy_id="demo",
            strategy_version="v1",
            source_evidence_id="source_1",
        )


def test_verified_card_claim_requires_matching_report(tmp_path) -> None:
    report = compare_signal_frames(
        _signals([0.6, 0.4]),
        _signals([0.6, 0.4]),
        strategy_id="demo",
        strategy_version="v1",
        source_evidence_id="source_1",
    )
    path = write_equivalence_report(report, tmp_path / "equivalence.json")
    receipt = verify_equivalence_claim(
        path,
        strategy_id="demo",
        strategy_version="v1",
        source_evidence_id="source_1",
    )
    assert receipt["status"] == "PASS"
    with pytest.raises(ValueError, match="claim mismatch"):
        verify_equivalence_claim(
            path,
            strategy_id="other",
            strategy_version="v1",
            source_evidence_id="source_1",
        )
