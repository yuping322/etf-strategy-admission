from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from etf_strategy_admission.runner import (
    BUNDLE_KNOWN_AT_TIMING_VERSION,
    _context,
    _historical_known_cutoffs,
)


def test_bundle_known_at_timing_uses_capture_before_next_open() -> None:
    calendar = pd.DatetimeIndex(["2026-08-28", "2026-08-31"])
    known_at = pd.Timestamp("2026-08-28T20:30:07+08:00")
    cutoffs = _historical_known_cutoffs(
        {
            "etf_market_daily": pd.DataFrame(
                {
                    "trade_date": calendar,
                    "known_at": [known_at, pd.Timestamp("2026-08-31T20:30:00+08:00")],
                }
            )
        },
        calendar,
        timing_version=BUNDLE_KNOWN_AT_TIMING_VERSION,
    )
    context = _context(
        config=SimpleNamespace(run_id="run", mode="admission"),
        as_of=calendar[0],
        effective=calendar[1],
        snapshot_id="snapshot",
        known_cutoff=cutoffs[calendar[0]],
    )

    assert pd.Timestamp(context.known_cutoff) == known_at
    assert pd.Timestamp(context.decision_at) == known_at
    assert pd.Timestamp(context.decision_at) < pd.Timestamp(context.effective_from)


def test_bundle_known_at_timing_rejects_missing_capture() -> None:
    calendar = pd.DatetimeIndex(["2026-08-28", "2026-08-31"])

    with pytest.raises(ValueError, match="requires explicit known_at"):
        _historical_known_cutoffs(
            {"etf_market_daily": pd.DataFrame({"trade_date": calendar})},
            calendar,
            timing_version=BUNDLE_KNOWN_AT_TIMING_VERSION,
        )
