"""Shared strategy invocation and calendar semantics for replay and paper."""

from __future__ import annotations

import pandas as pd

from .core.rebalance_calendar import should_rebalance_on_date
from .runtime_spec import RuntimeSpec
from .strategy_api import StrategyRequest


def _evaluate_strategy(strategy: object, request: StrategyRequest):
    """Invoke the new function contract (legacy adapters return DataFrames)."""
    if not callable(strategy):
        raise TypeError("registered strategy entrypoint is not callable")
    result = strategy(request)  # type: ignore[operator]
    if hasattr(result, "intents") and hasattr(result, "status"):
        return result
    from .intent.models import IntentBuildResult

    if isinstance(result, pd.DataFrame):
        from .intent.models import build_intent_snapshot

        snapshot = build_intent_snapshot(
            result,
            strategy_id=request.runtime.strategy_id,
            strategy_version=request.runtime.strategy_version,
            intent_id=str(result["intent_id"].iloc[0])
            if "intent_id" in result and not result.empty
            else f"{request.runtime.strategy_id}_{request.context.as_of_date.isoformat()}",
            as_of_date=request.context.as_of_date,
            universe_snapshot_id=request.context.data_snapshot_id,
            profile_id=request.runtime.profile_id,
            runtime_spec_hash=request.runtime.runtime_spec_hash,
        )
        return IntentBuildResult(intents=result, observations=result, snapshot=snapshot)
    raise TypeError("strategy entrypoint must return IntentBuildResult")


def _should_rebalance(
    runtime: RuntimeSpec,
    as_of: pd.Timestamp,
    previous: pd.Timestamp | None,
    *,
    calendar: pd.DatetimeIndex | None = None,
) -> bool:
    return should_rebalance_on_date(
        runtime.signal_config.get("rebalance", {}),
        as_of,
        previous,
        calendar=calendar,
    )


def _shanghai_timestamp(value: object) -> pd.Timestamp:
    if value is None or isinstance(value, bool):
        raise ValueError(f"invalid timestamp for Asia/Shanghai conversion: {value!r}")
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        raise ValueError(f"invalid/NaT timestamp for Asia/Shanghai conversion: {value!r}")
    return (
        timestamp.tz_localize("Asia/Shanghai")
        if timestamp.tzinfo is None
        else timestamp.tz_convert("Asia/Shanghai")
    )
