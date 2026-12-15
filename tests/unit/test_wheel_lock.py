from __future__ import annotations

import os
from pathlib import Path

import pytest

from etf_strategy_admission.dependency.wheel_lock import verify_wheel_lock


def test_strategy_wheel_lock_matches_release_directory() -> None:
    root = Path(__file__).parents[2]
    configured = os.environ.get("ETF_STRATEGY_WHEEL_DIR")
    if not configured:
        pytest.skip("ETF_STRATEGY_WHEEL_DIR is not configured")
    wheel_dir = Path(configured)
    if not wheel_dir.exists():
        pytest.skip("release wheel directory is not present")
    receipt = verify_wheel_lock(root / "dependency/strategy_wheels.lock.yaml", wheel_dir)
    assert receipt["status"] == "PASS"
    assert receipt["wheel_count"] == 16
