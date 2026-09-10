"""Shared immutable domain models.

The first implementation deliberately keeps models small and dependency-light.
Pandas is used at the I/O boundary; orchestration state is represented by
frozen dataclasses.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass(frozen=True)
class StrategyCard:
    strategy_id: str
    version: str
    display_name: str
    status: str
    family: str
    raw: Mapping[str, Any]
    sha256: str

    @property
    def hold_days(self) -> int | None:
        value = self.raw.get("signal_definition", {}).get("hold_days")
        return int(value) if value is not None else None

    @property
    def primary_execution_model(self) -> str:
        execution = self.raw.get("execution", {})
        return str(execution.get("primary_model", "next_open"))

    @property
    def allowed_execution_models(self) -> frozenset[str]:
        execution = self.raw.get("execution", {})
        models = execution.get("alternatives", []) or []
        return frozenset([self.primary_execution_model, *[str(item) for item in models]])

    @property
    def risk_budget(self) -> Mapping[str, Any]:
        return self.raw.get("risk_budget", {})

    @property
    def requested_role(self) -> str:
        return str(self.raw.get("admission", {}).get("requested_role", "None"))


@dataclass(frozen=True)
class DecisionContext:
    run_id: str
    as_of_date: date
    known_cutoff: datetime
    decision_at: datetime
    effective_from: datetime
    mode: str
    data_snapshot_id: str
    calendar_id: str = "default"


@dataclass(frozen=True)
class ExecutionScenario:
    scenario_id: str
    execution_model: str = "next_open"
    commission_rate: float = 0.0003
    exchange_fee_rate: float = 0.0001
    tax_rate: float = 0.0
    slippage_bps: float = 1.0
    impact_bps: float = 0.0
    premium_discount_bps: float = 0.0
    participation_rate: float = 0.02
    min_trade_notional: float = 10_000.0
    lot_size: int = 100
    drift_threshold: float = 0.0
    cash_buffer: float = 0.0
    allow_renormalize_after_reject: bool = False
    policy_id: str = "etf_execution_policy"
    policy_version: str = "1.0"
    max_abs_premium_discount_bps: float | None = None
    allow_stale_underlying: bool = False
    scenario_role: str = "sensitivity"

    def __post_init__(self) -> None:
        if self.scenario_role not in {"primary", "sensitivity", "stress"}:
            raise ValueError("scenario_role must be primary, sensitivity or stress")
        if self.execution_model not in {"next_open", "next_close"}:
            raise ValueError(f"unsupported execution_model: {self.execution_model}")
        if not 0 <= self.participation_rate <= 1:
            raise ValueError("participation_rate must be in [0, 1]")
        if self.lot_size < 1:
            raise ValueError("lot_size must be positive")
        if self.min_trade_notional < 0:
            raise ValueError("min_trade_notional must be non-negative")
        if self.drift_threshold < 0:
            raise ValueError("drift_threshold must be non-negative")
        if self.max_abs_premium_discount_bps is not None and self.max_abs_premium_discount_bps < 0:
            raise ValueError("max_abs_premium_discount_bps must be non-negative")


@dataclass(frozen=True)
class PortfolioState:
    cash: float
    holdings: Mapping[str, float] = field(default_factory=dict)
    nav: float = 1_000_000.0


@dataclass(frozen=True)
class DataSnapshot:
    snapshot_id: str
    datasets: Mapping[str, Mapping[str, Any]]
    fingerprint: str
    status: str = "PASS"
    provider_snapshot: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReviewResult:
    strategy_id: str
    strategy_version: str
    decision: str
    engineering_status: str
    reasons: tuple[str, ...]
    artifacts: Mapping[str, str] = field(default_factory=dict)
