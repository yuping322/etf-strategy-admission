"""Small, function-oriented API exposed to strategy bundles.

Strategy bundles intentionally look like the original research scripts: one
module with a public ``generate_intent`` function and private helper
functions.  The core owns the request object and the common Intent assembly;
bundles only implement the selection rule.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

import numpy as np
import pandas as pd

from .data.views import StrategyDataView
from .intent.models import IntentBuildResult, build_intent_snapshot, empty_intent_frame
from .models import DecisionContext, PortfolioStateView
from .runtime_spec import RuntimeSpec


@dataclass(frozen=True)
class StrategyRequest:
    """One PIT-bounded strategy evaluation request."""

    runtime: RuntimeSpec
    context: DecisionContext
    data: StrategyDataView
    trigger: str = "signal"
    portfolio_state: PortfolioStateView | None = None


class IntentStrategy(Protocol):
    """Callable entrypoint implemented by one strategy module."""

    def __call__(self, request: StrategyRequest) -> IntentBuildResult: ...


def cap_weights_with_cash(
    weights: Mapping[str, float],
    cap: float | None,
) -> tuple[dict[str, float], float]:
    """Normalize positive finite weights under a single-asset cap, routing overflow to cash.

    Returns ``(capped_weights, cash_target_weight)`` such that:
    - Every weight in ``capped_weights`` is finite, strictly positive, and ``<= cap``.
    - ``sum(capped_weights.values()) + cash_target_weight == 1.0`` (within float tolerance).
    - When ``len(clean) * cap < 1.0``, each asset is capped at ``cap`` and the
      unallocatable residual is explicitly returned as ``cash_target_weight``
      instead of silently relaxing the cap.
    """

    clean: dict[str, float] = {}
    for key, raw_value in weights.items():
        value = float(raw_value)
        if math.isfinite(value) and value > 0.0:
            clean[str(key)] = value
    total = sum(clean.values())
    if not clean or not math.isfinite(total) or total <= 0.0:
        return {}, 1.0

    clean = {key: value / total for key, value in clean.items()}
    if cap is None:
        return clean, 0.0

    cap_val = float(cap)
    if not math.isfinite(cap_val) or not (0.0 < cap_val <= 1.0):
        raise ValueError("cap must be finite and in (0, 1]")
    if cap_val >= 1.0:
        return clean, 0.0

    if len(clean) * cap_val < 1.0 - 1e-12:
        capped = {key: cap_val for key in clean}
        cash = max(0.0, 1.0 - sum(capped.values()))
        return capped, cash

    for _ in range(len(clean) + 2):
        over = [key for key, value in clean.items() if value > cap_val + 1e-12]
        if not over:
            break
        excess = sum(clean[key] - cap_val for key in over)
        for key in over:
            clean[key] = cap_val
        under = [key for key in clean if key not in over]
        if not under:
            break
        base = sum(clean[key] for key in under)
        if base <= 0.0:
            inc = excess / len(under)
            for key in under:
                clean[key] += inc
        else:
            for key in under:
                clean[key] += excess * clean[key] / base

    for key in list(clean):
        if clean[key] > cap_val:
            clean[key] = cap_val
        if clean[key] <= 1e-15:
            clean.pop(key, None)

    risk_total = sum(clean.values())
    if risk_total <= 0.0:
        return {}, 1.0
    if risk_total > 1.0 + 1e-12:
        clean = {key: value / risk_total for key, value in clean.items()}
        risk_total = sum(clean.values())
    cash = max(0.0, 1.0 - risk_total)
    if cash <= 1e-12:
        cash = 0.0
    return clean, cash


def _build_intent_id(request: StrategyRequest) -> str:
    profile_part = str(request.runtime.profile_id or "default").strip() or "default"
    return (
        f"{request.runtime.strategy_id}_"
        f"{request.runtime.strategy_version}_"
        f"{profile_part}_"
        f"{request.context.as_of_date.isoformat()}"
    )


def make_target_portfolio(
    request: StrategyRequest,
    ranked: pd.DataFrame,
    *,
    observations: pd.DataFrame | None = None,
    rebalance_reason: str = "signal",
    status: str | None = None,
    cash_target_weight: float | None = None,
    reason_codes: tuple[str, ...] = (),
    warnings: tuple[str, ...] = (),
) -> IntentBuildResult:
    """Assemble the stable TargetPortfolioIntent frame for a strategy.

    ``ranked`` is deliberately a small strategy-owned frame.  It must contain
    ``security_code``, ``sleeve``, ``tracking_index_id``, ``clone_group_id``
    and ``score_raw``; an optional ``target_weight`` and gate fields are
    carried through.  All schema plumbing lives here so it is not duplicated
    in every bundle.

    Active full liquidation to cash is represented explicitly by
    ``status="READY"`` with an empty ``ranked`` frame and
    ``cash_target_weight=1.0`` (distinct from ``NO_SIGNAL`` / ``NO_REBALANCE``,
    which preserves the existing portfolio without emitting a snapshot).
    """

    observations = observations.copy() if observations is not None else ranked.copy()
    if cash_target_weight is not None:
        cash_val = float(cash_target_weight)
        if not math.isfinite(cash_val) or not (0.0 <= cash_val <= 1.0):
            raise ValueError("cash_target_weight must be finite and in [0,1]")
        cash_target_weight = cash_val

    if status in {"NO_REBALANCE", "NO_SIGNAL", "DATA_BLOCKED"}:
        normalized_status = "NO_REBALANCE" if status in {"NO_REBALANCE", "NO_SIGNAL"} else status
        return IntentBuildResult(
            intents=empty_intent_frame(),
            observations=observations,
            warnings=warnings,
            status=normalized_status,
            reason_codes=reason_codes,
        )

    is_explicit_full_cash = (
        cash_target_weight is not None and abs(cash_target_weight - 1.0) <= 1e-12
    )
    if ranked.empty or is_explicit_full_cash:
        if status is None and is_explicit_full_cash:
            normalized_status = "READY"
        else:
            normalized_status = status or "NO_REBALANCE"
        if normalized_status == "NO_SIGNAL":
            normalized_status = "NO_REBALANCE"
        snapshot = None
        if normalized_status == "READY":
            effective_cash = 1.0 if cash_target_weight is None else cash_target_weight
            snapshot = build_intent_snapshot(
                empty_intent_frame(),
                strategy_id=request.runtime.strategy_id,
                strategy_version=request.runtime.strategy_version,
                intent_id=_build_intent_id(request),
                as_of_date=request.context.as_of_date,
                universe_snapshot_id=request.context.data_snapshot_id,
                profile_id=request.runtime.profile_id,
                runtime_spec_hash=request.runtime.runtime_spec_hash,
                cash_target_weight=effective_cash,
            )
        return IntentBuildResult(
            intents=empty_intent_frame(),
            observations=observations,
            warnings=warnings,
            status=normalized_status,
            reason_codes=reason_codes,
            snapshot=snapshot,
        )

    required = {
        "security_code",
        "sleeve",
        "tracking_index_id",
        "clone_group_id",
        "score_raw",
    }
    missing = sorted(required - set(ranked.columns))
    if missing:
        raise ValueError(f"strategy ranked frame missing columns: {missing}")

    signal = request.runtime.signal_config
    gate = signal.get("gate", {})
    gate_id = str(gate.get("gate_id", "")) if isinstance(gate, Mapping) else ""
    gate_version = str(gate.get("gate_version", "")) if isinstance(gate, Mapping) else ""
    ranked = ranked.sort_values(["score_raw", "security_code"], ascending=[False, True]).copy()
    auto_equal_weight = "target_weight" not in ranked
    if auto_equal_weight:
        ranked["target_weight"] = 1.0 / len(ranked)
    ranked["target_weight"] = pd.to_numeric(ranked["target_weight"], errors="coerce")
    if (
        ranked["target_weight"].isna().any()
        or (~np.isfinite(ranked["target_weight"])).any()
        or (ranked["target_weight"] < 0).any()
    ):
        raise ValueError("strategy target weights must be finite and non-negative")
    total = float(ranked["target_weight"].sum())
    if not np.isfinite(total) or total <= 0:
        raise ValueError("strategy target weights must have a positive sum")
    risk_target = 1.0 - float(cash_target_weight) if cash_target_weight is not None else 1.0
    if not 0.0 <= risk_target <= 1.0:
        raise ValueError("cash_target_weight must be in [0,1]")
    ranked["target_weight"] = ranked["target_weight"] / total * risk_target
    if (
        auto_equal_weight
        and request.runtime.max_single_etf_weight is not None
        and request.runtime.max_single_etf_weight > 0
    ):
        cap = float(request.runtime.max_single_etf_weight)
        if (ranked["target_weight"] > cap + 1e-12).any():
            ranked["target_weight"] = ranked["target_weight"].clip(upper=cap)
            cash_target_weight = max(0.0, 1.0 - float(ranked["target_weight"].sum()))
    ranked["rank_pct"] = np.linspace(1.0, 1.0 / len(ranked), len(ranked))

    intent_id = _build_intent_id(request)
    rows: list[dict[str, object]] = []
    for _, row in ranked.iterrows():
        rows.append(
            {
                "run_id": request.context.run_id,
                "schema_version": "target_portfolio_intent/1.0",
                "strategy_id": request.runtime.strategy_id,
                "strategy_version": request.runtime.strategy_version,
                "intent_id": intent_id,
                "as_of_date": request.context.as_of_date,
                "signal_instance": str(signal.get("signal_instance", "close")),
                "security_code": str(row["security_code"]),
                "asset_type": "etf",
                "sleeve": row["sleeve"],
                "tracking_index_id": row["tracking_index_id"],
                "clone_group_id": row["clone_group_id"],
                "target_weight": float(row["target_weight"]),
                "score_raw": float(row["score_raw"]),
                "score": float(row.get("score", row["score_raw"])),
                "rank_pct": float(row["rank_pct"]),
                "known_at": request.context.known_cutoff,
                "decision_at": request.context.decision_at,
                "effective_from": request.context.effective_from,
                "rebalance_reason": rebalance_reason,
                "gate_id": str(row.get("gate_id", gate_id)),
                "gate_version": str(row.get("gate_version", gate_version)),
                "gate_state": str(row.get("gate_state", "NONE")),
                "exposure_multiplier": float(row.get("exposure_multiplier", 1.0)),
                "source_quality": "catalog",
                "source_artifact": "etf_market_daily",
                "source_fingerprint": request.context.data_snapshot_id,
            }
        )
    snapshot = build_intent_snapshot(
        pd.DataFrame(rows),
        strategy_id=request.runtime.strategy_id,
        strategy_version=request.runtime.strategy_version,
        intent_id=intent_id,
        as_of_date=request.context.as_of_date,
        universe_snapshot_id=request.context.data_snapshot_id,
        profile_id=request.runtime.profile_id,
        runtime_spec_hash=request.runtime.runtime_spec_hash,
        cash_target_weight=cash_target_weight,
    )
    return IntentBuildResult(
        intents=pd.DataFrame(rows),
        observations=observations,
        warnings=warnings,
        status=status or "READY",
        reason_codes=reason_codes,
        snapshot=snapshot,
    )
