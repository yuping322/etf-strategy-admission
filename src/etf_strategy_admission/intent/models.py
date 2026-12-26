"""Target portfolio intent helpers."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from typing import Any

import pandas as pd

INTENT_COLUMNS = [
    "run_id",
    "schema_version",
    "strategy_id",
    "strategy_version",
    "intent_id",
    "as_of_date",
    "signal_instance",
    "security_code",
    "asset_type",
    "sleeve",
    "tracking_index_id",
    "clone_group_id",
    "target_weight",
    "score_raw",
    "score",
    "rank_pct",
    "known_at",
    "decision_at",
    "effective_from",
    "rebalance_reason",
    "gate_id",
    "gate_version",
    "gate_state",
    "exposure_multiplier",
    "source_quality",
    "source_artifact",
    "source_fingerprint",
]


@dataclass(frozen=True)
class IntentBuildResult:
    intents: pd.DataFrame
    observations: pd.DataFrame
    warnings: tuple[str, ...] = ()
    status: str = "READY"
    reason_codes: tuple[str, ...] = ()
    snapshot: IntentSnapshot | None = None

    def __post_init__(self) -> None:
        normalized = "NO_REBALANCE" if self.status == "NO_SIGNAL" else self.status
        if normalized not in {"READY", "NO_REBALANCE", "DATA_BLOCKED"}:
            raise ValueError(f"unsupported intent build status: {self.status}")
        object.__setattr__(self, "status", normalized)
        if normalized == "READY" and self.intents is None:
            raise ValueError("READY requires an intents frame")
        if normalized == "READY" and self.snapshot is None:
            raise ValueError("READY requires an IntentSnapshot")
        if normalized == "READY" and self.snapshot is not None and not self.intents.empty:
            if not self.intents["intent_id"].astype(str).eq(self.snapshot.intent_id).all():
                raise ValueError("IntentSnapshot intent_id does not match target rows")
        if normalized == "NO_REBALANCE" and self.intents is not None and not self.intents.empty:
            raise ValueError("NO_REBALANCE must not carry intents")
        if normalized == "DATA_BLOCKED" and self.intents is not None and not self.intents.empty:
            raise ValueError("DATA_BLOCKED must not carry intents")


@dataclass(frozen=True)
class IntentSnapshot:
    strategy_id: str
    strategy_version: str
    intent_id: str
    as_of_date: date
    is_full_snapshot: bool
    cash_target_weight: float
    total_risk_target: float
    universe_snapshot_id: str
    profile_id: str
    runtime_spec_hash: str
    intent_hash: str

    def payload(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "intent_id": self.intent_id,
            "as_of_date": self.as_of_date.isoformat(),
            "is_full_snapshot": self.is_full_snapshot,
            "cash_target_weight": self.cash_target_weight,
            "total_risk_target": self.total_risk_target,
            "universe_snapshot_id": self.universe_snapshot_id,
            "profile_id": self.profile_id,
            "runtime_spec_hash": self.runtime_spec_hash,
            "intent_hash": self.intent_hash,
        }


def build_intent_snapshot(
    intents: pd.DataFrame,
    *,
    strategy_id: str,
    strategy_version: str,
    intent_id: str,
    as_of_date: date,
    universe_snapshot_id: str,
    profile_id: str,
    runtime_spec_hash: str,
    cash_target_weight: float | None = None,
    is_full_snapshot: bool = True,
) -> IntentSnapshot:
    frame = intents.sort_values(
        [column for column in ("security_code", "target_weight") if column in intents]
    ).copy()
    records = frame.to_dict(orient="records")
    encoded = json.dumps(
        records, sort_keys=True, default=str, ensure_ascii=False, allow_nan=False
    ).encode()
    intent_hash = hashlib.sha256(encoded).hexdigest()
    total_risk = (
        float(
            pd.to_numeric(frame.get("target_weight", pd.Series(dtype=float)), errors="coerce").sum()
        )
        if not frame.empty
        else 0.0
    )
    if total_risk < -1e-12:
        raise ValueError("target weights must be non-negative")
    cash = (
        float(cash_target_weight) if cash_target_weight is not None else max(0.0, 1.0 - total_risk)
    )
    if not 0.0 <= cash <= 1.0:
        raise ValueError("cash_target_weight must be in [0,1]")
    if abs(total_risk + cash - 1.0) > 1e-8:
        raise ValueError("target risk and cash weights must sum to one")
    return IntentSnapshot(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        intent_id=intent_id,
        as_of_date=as_of_date,
        is_full_snapshot=is_full_snapshot,
        cash_target_weight=cash,
        total_risk_target=total_risk,
        universe_snapshot_id=universe_snapshot_id,
        profile_id=profile_id,
        runtime_spec_hash=runtime_spec_hash,
        intent_hash=intent_hash,
    )


@dataclass(frozen=True)
class IntentValidationResult:
    valid: pd.DataFrame
    rejected: pd.DataFrame
    warnings: tuple[str, ...] = ()
    status: str = "READY"
    reason_codes: tuple[str, ...] = ()
    risk_board: pd.DataFrame | None = None


def empty_intent_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=INTENT_COLUMNS)
