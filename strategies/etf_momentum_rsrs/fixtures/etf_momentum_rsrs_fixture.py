"""Fixed-weight fixture strategy."""

from __future__ import annotations

import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    weights = request.runtime.signal_config.get("weights", {})
    if not isinstance(weights, dict):
        raise ValueError("fixture signal_definition.weights must be a mapping")
    universe = request.data.universe().copy()
    universe["security_code"] = universe["security_code"].astype(str)
    universe = universe.set_index("security_code")
    rows: list[dict[str, object]] = []
    for security_code, weight in weights.items():
        code = str(security_code)
        if code not in universe.index:
            raise ValueError(f"unknown fixture ETF: {code}")
        meta = universe.loc[code]
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(weight),
                "target_weight": float(weight),
            }
        )
    return make_target_portfolio(
        request,
        pd.DataFrame(rows),
        observations=pd.DataFrame(rows),
        rebalance_reason="schedule",
    )
