"""Shared immutable domain models.

The first implementation deliberately keeps models small and dependency-light.
Pandas is used at the I/O boundary; orchestration state is represented by
frozen dataclasses.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType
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

    @property
    def source_provenance(self) -> Mapping[str, Any]:
        prov = self.raw.get("source_provenance")
        return prov if isinstance(prov, Mapping) else {}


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
    auto_size_down_for_fees: bool = True
    min_commission: float = 0.0

    def __post_init__(self) -> None:
        if self.scenario_role not in {"primary", "sensitivity", "stress"}:
            raise ValueError("scenario_role must be primary, sensitivity or stress")
        if self.execution_model not in {"next_open", "next_close", "intraday_trigger"}:
            raise ValueError(f"unsupported execution_model: {self.execution_model}")
        for field_name in (
            "commission_rate",
            "exchange_fee_rate",
            "tax_rate",
            "slippage_bps",
            "impact_bps",
            "min_trade_notional",
            "drift_threshold",
        ):
            val = getattr(self, field_name)
            if not math.isfinite(val) or val < 0:
                raise ValueError(f"{field_name} must be finite and non-negative")
        if not math.isfinite(self.premium_discount_bps):
            raise ValueError("premium_discount_bps must be finite")
        if not math.isfinite(self.participation_rate) or not 0 <= self.participation_rate <= 1:
            raise ValueError("participation_rate must be in [0, 1]")
        if not math.isfinite(self.cash_buffer) or not 0 <= self.cash_buffer <= 1:
            raise ValueError("cash_buffer must be in [0, 1]")
        if self.lot_size < 1:
            raise ValueError("lot_size must be positive")
        if not math.isfinite(self.min_commission) or self.min_commission < 0:
            raise ValueError("min_commission must be finite and non-negative")
        if self.max_abs_premium_discount_bps is not None and (
            not math.isfinite(self.max_abs_premium_discount_bps)
            or self.max_abs_premium_discount_bps < 0
        ):
            raise ValueError("max_abs_premium_discount_bps must be finite and non-negative")


@dataclass(frozen=True)
class PortfolioState:
    cash: float
    holdings: Mapping[str, float] = field(default_factory=dict)
    nav: float = 1_000_000.0


@dataclass(frozen=True)
class PositionSnapshot:
    """Immutable, point-in-time view of one held ETF position as of T close."""

    code: str
    shares: float
    avg_cost: float
    market_value: float
    weight: float
    holding_sessions: int
    peak_price_since_entry: float
    unrealized_return: float
    locked_shares: float = 0.0


@dataclass(frozen=True)
class PortfolioStateView:
    """Immutable, point-in-time portfolio state passed optionally to strategies (F-04)."""

    as_of_date: date
    nav: float
    cash: float
    peak_nav: float
    current_drawdown: float
    positions: Mapping[str, PositionSnapshot] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.positions, MappingProxyType):
            object.__setattr__(self, "positions", MappingProxyType(dict(self.positions)))


@dataclass(frozen=True)
class OrderIntent:
    """Optional trigger-aware order intent contract (F-08 reservation)."""

    security_code: str
    target_weight: float
    trigger_type: str = "market"
    trigger_price: float | None = None

    def __post_init__(self) -> None:
        if self.trigger_type not in {"market", "stop_loss", "take_profit"}:
            raise ValueError(f"unsupported trigger_type: {self.trigger_type}")
        if self.trigger_type != "market" and (
            self.trigger_price is None or self.trigger_price <= 0
        ):
            raise ValueError("trigger_price must be positive for non-market trigger_type")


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


V2_OR_NEWER_RULE_SETS: frozenset[str] = frozenset(
    {
        "etf_decision_rules/2.0",
        "etf_decision_rules/3.0",
    }
)


def is_v2_or_newer_rules(rule_set_id: str) -> bool:
    """Return True when rule_set_id uses the v2+ decision-rule contract."""
    return str(rule_set_id) in V2_OR_NEWER_RULE_SETS
