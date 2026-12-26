from pathlib import Path

import pytest
import yaml

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import cap_weights_with_cash
from tests.strategy_lab_support import strategy_bundle_dir


@pytest.mark.parametrize("combo", "abc")
@pytest.mark.requires_strategy_lab
def test_momentum_sizing_respects_index_limit(combo: str) -> None:
    root = Path(__file__).resolve().parents[2]
    cfg = yaml.safe_load((root / f"config/daily_paper_combo_{combo}.yaml").read_text())
    (row,) = [r for r in cfg["strategies"] if r["strategy_id"] == "etf_momentum_return"]
    base = strategy_bundle_dir("etf_momentum_return")
    profile = load_profile(
        base / "profiles" / (row["profile_id"] + ".yaml"),
        strategy_id=row["strategy_id"],
        strategy_version=row["version"],
        profile_id=row["profile_id"],
    )
    runtime = build_runtime_spec(
        load_card(base / "strategy.yaml"),
        profile=profile,
        profile_id=row["profile_id"],
        allocation=row["allocation"],
        mode="experimental_paper",
    )
    assert runtime.max_single_etf_weight == runtime.max_underlying_weight == 0.40
    weights, cash = cap_weights_with_cash(
        {"a": 8.0, "b": 1.0, "c": 1.0}, runtime.max_single_etf_weight
    )
    assert max(weights.values()) <= 0.4
    assert sum(weights.values()) + cash == pytest.approx(1.0)
