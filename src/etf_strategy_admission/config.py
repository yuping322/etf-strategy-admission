"""Admission configuration loading."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .models import ExecutionScenario


@dataclass(frozen=True)
class StrategyAllocation:
    strategy_id: str
    version: str
    allocation: float
    profile_id: str
    run_state: str = "ACTIVE"
    required: bool = False
    enabled: bool = True
    forward_start_after: str = ""
    forward_eligibility: Path | None = None
    freeze_manifest: Path | None = None


@dataclass(frozen=True)
class AdmissionConfig:
    schema_version: str
    run_id: str
    mode: str
    start: str
    end: str
    as_of: datetime
    output_root: Path
    allocations: tuple[StrategyAllocation, ...]
    primary_scenario: str
    scenarios: tuple[ExecutionScenario, ...]
    benchmark_id: str
    strict: bool
    decision_rule_set: str
    fail_closed: bool
    lockbox_available: bool = False
    periods: tuple[tuple[str, str, str], ...] = ()
    require_bundle_manifest: bool = False
    decision_timing_version: str = "historical_t_close_1600/v1"
    base_portfolio: dict[str, str] | None = None
    universe_memberships_path: Path | None = None

    def __post_init__(self) -> None:
        if self.decision_rule_set != "etf_decision_rules/2.0":
            return
        primary_count = sum(item.scenario_role == "primary" for item in self.scenarios)
        if primary_count != 1:
            raise ValueError("Rules v2 requires exactly one primary scenario")
        if not any(
            item.scenario_id == self.primary_scenario and item.scenario_role == "primary"
            for item in self.scenarios
        ):
            raise ValueError("primary_scenario must identify the primary scenario")
        if not any(item.scenario_role == "stress" for item in self.scenarios):
            raise ValueError("Rules v2 requires at least one stress scenario")


def load_config(path: str | Path) -> AdmissionConfig:
    config_path = Path(path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("admission config must be a mapping")
    if raw.get("schema_version") != "etf_admission_config/1.0":
        raise ValueError("unsupported admission config schema")
    run = raw.get("run", {})
    evaluation = raw.get("evaluation", {})
    data = raw.get("data", {})
    outputs = raw.get("outputs", {})
    decision = raw.get("decision", {})
    periods = _periods(evaluation.get("periods", {}))
    allocations = tuple(_allocation(item) for item in raw.get("strategies", []))
    if not allocations:
        raise ValueError("at least one strategy is required")
    if sum(item.allocation for item in allocations) > 1.0 + 1e-12:
        raise ValueError("strategy allocations exceed portfolio weight one")
    scenarios = tuple(_scenario(item) for item in evaluation.get("scenarios", []))
    if not scenarios:
        raise ValueError("at least one execution scenario is required")
    primary = str(evaluation.get("primary_scenario", scenarios[0].scenario_id))
    if primary not in {item.scenario_id for item in scenarios}:
        raise ValueError(f"primary scenario not found: {primary}")
    # Older v1 files did not carry a role.  Infer the configured primary so
    # their replay remains compatible; v2 applies the stricter stress check.
    scenarios = tuple(
        item
        if item.scenario_id != primary or item.scenario_role == "primary"
        else _with_role(item, "primary")
        for item in scenarios
    )
    if str(decision.get("rule_set", "etf_admission_rules_v1")) == "etf_decision_rules/2.0":
        primary_count = sum(item.scenario_role == "primary" for item in scenarios)
        if primary_count != 1:
            raise ValueError("Rules v2 requires exactly one primary scenario")
        if (
            next(item for item in scenarios if item.scenario_id == primary).scenario_role
            != "primary"
        ):
            raise ValueError("evaluation.primary_scenario must have scenario_role=primary")
        if not any(item.scenario_role == "stress" for item in scenarios):
            raise ValueError("Rules v2 requires at least one stress scenario")
    as_of_raw = run.get("as_of")
    if as_of_raw is None:
        raise ValueError("run.as_of is required")
    as_of = datetime.fromisoformat(str(as_of_raw))
    run_id = str(run.get("run_id", ""))
    if not run_id:
        raise ValueError("run.run_id is required")
    return AdmissionConfig(
        schema_version=str(raw["schema_version"]),
        run_id=run_id,
        mode=str(run.get("mode", "admission")),
        start=str(run["start"]),
        end=str(run["end"]),
        as_of=as_of,
        output_root=Path(str(outputs.get("root", "var/runs"))),
        allocations=allocations,
        primary_scenario=primary,
        scenarios=scenarios,
        benchmark_id=str(evaluation.get("benchmark_id", "cash")),
        strict=bool(data.get("strict", True)),
        decision_rule_set=str(decision.get("rule_set", "etf_admission_rules_v1")),
        fail_closed=bool(decision.get("fail_closed", True)),
        lockbox_available=bool(decision.get("lockbox_available", False)),
        periods=periods,
        require_bundle_manifest=bool(data.get("require_bundle_manifest", False)),
        decision_timing_version=str(
            data.get("decision_timing_version", "historical_t_close_1600/v1")
        ),
        base_portfolio=(
            {str(key): str(value) for key, value in evaluation.get("base_portfolio", {}).items()}
            if isinstance(evaluation.get("base_portfolio"), dict)
            else None
        ),
        universe_memberships_path=(
            Path(str(data["universe_memberships_path"]))
            if data.get("universe_memberships_path")
            else None
        ),
    )


def _allocation(raw: Any) -> StrategyAllocation:
    if not isinstance(raw, dict):
        raise ValueError("strategy allocation must be a mapping")
    return StrategyAllocation(
        strategy_id=str(raw["strategy_id"]),
        version=str(raw["version"]),
        allocation=float(raw.get("allocation", 0.0)),
        profile_id=str(raw.get("profile_id", "default")),
        run_state=str(raw.get("run_state", "ACTIVE")),
        required=bool(raw.get("required", False)),
        enabled=bool(raw.get("enabled", True)),
        forward_start_after=str(raw.get("forward_start_after", "")),
    )


def _scenario(raw: Any) -> ExecutionScenario:
    if isinstance(raw, str):
        return ExecutionScenario(scenario_id=raw)
    if not isinstance(raw, dict):
        raise ValueError("execution scenario must be a mapping")
    return ExecutionScenario(
        scenario_id=str(raw["scenario_id"]),
        scenario_role=str(raw.get("scenario_role", "sensitivity")),
        execution_model=str(raw.get("execution_model", "next_open")),
        commission_rate=float(raw.get("commission_rate", 0.0003)),
        exchange_fee_rate=float(raw.get("exchange_fee_rate", 0.0001)),
        tax_rate=float(raw.get("tax_rate", 0.0)),
        slippage_bps=float(raw.get("slippage_bps", 1.0)),
        impact_bps=float(raw.get("impact_bps", 0.0)),
        premium_discount_bps=float(raw.get("premium_discount_bps", 0.0)),
        participation_rate=float(raw.get("participation_rate", 0.02)),
        min_trade_notional=float(raw.get("min_trade_notional", 10_000.0)),
        lot_size=int(raw.get("lot_size", 100)),
        drift_threshold=float(raw.get("drift_threshold", 0.0)),
        cash_buffer=float(raw.get("cash_buffer", 0.0)),
        allow_renormalize_after_reject=bool(raw.get("allow_renormalize_after_reject", False)),
        policy_id=str(raw.get("policy_id", "etf_execution_policy")),
        policy_version=str(raw.get("policy_version", "1.0")),
        max_abs_premium_discount_bps=(
            float(raw["max_abs_premium_discount_bps"])
            if raw.get("max_abs_premium_discount_bps") is not None
            else None
        ),
        allow_stale_underlying=bool(raw.get("allow_stale_underlying", False)),
        auto_size_down_for_fees=bool(raw.get("auto_size_down_for_fees", True)),
    )


def _with_role(scenario: ExecutionScenario, role: str) -> ExecutionScenario:
    """Return a scenario with an inferred role without mutating the dataclass."""
    values = dict(scenario.__dict__)
    values["scenario_role"] = role
    return ExecutionScenario(**values)


def _periods(raw: Any) -> tuple[tuple[str, str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError("evaluation.periods must be a mapping")
    result = []
    for label, value in raw.items():
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError(f"period {label} must be [start, end]")
        result.append((str(label), str(value[0]), str(value[1])))
    return tuple(result)
