"""Admission configuration loading."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .models import ExecutionScenario, is_v2_or_newer_rules
from .primitives import parse_strict_bool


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

    def __post_init__(self) -> None:
        if not math.isfinite(self.allocation) or not 0.0 <= self.allocation <= 1.0:
            raise ValueError(f"strategy allocation must be finite and in [0, 1]: {self.allocation}")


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
        if not is_v2_or_newer_rules(self.decision_rule_set):
            return
        primary_count = sum(item.scenario_role == "primary" for item in self.scenarios)
        if primary_count != 1:
            raise ValueError("Rules v2+ requires exactly one primary scenario")
        if not any(
            item.scenario_id == self.primary_scenario and item.scenario_role == "primary"
            for item in self.scenarios
        ):
            raise ValueError("primary_scenario must identify the primary scenario")
        if not any(item.scenario_role == "stress" for item in self.scenarios):
            raise ValueError("Rules v2+ requires at least one stress scenario")


def resolve_config_relative_path(raw_path: str | Path, config_path: str | Path) -> Path:
    """Resolve a path relative to the configuration file's directory to avoid CWD drift."""
    candidate = Path(str(raw_path)).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    base_dir = Path(config_path).expanduser().resolve().parent
    return (base_dir / candidate).resolve()


def normalize_daily_config_paths(daily_config: Any, config_path: str | Path) -> Any:
    """Resolve relative state_dir/report_dir on a DailyPaperConfig against config_path's parent."""
    updates: dict[str, Path] = {}
    for field_name in ("state_dir", "report_dir"):
        current = getattr(daily_config, field_name, None)
        if current is not None:
            updates[field_name] = resolve_config_relative_path(current, config_path)
    if not updates:
        return daily_config
    return replace(daily_config, **updates)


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
    # their replay remains compatible; v2+ applies the stricter stress check.
    scenarios = tuple(
        item
        if item.scenario_id != primary or item.scenario_role == "primary"
        else _with_role(item, "primary")
        for item in scenarios
    )
    if is_v2_or_newer_rules(str(decision.get("rule_set", "etf_admission_rules_v1"))):
        primary_count = sum(item.scenario_role == "primary" for item in scenarios)
        if primary_count != 1:
            raise ValueError("Rules v2+ requires exactly one primary scenario")
        if (
            next(item for item in scenarios if item.scenario_id == primary).scenario_role
            != "primary"
        ):
            raise ValueError("evaluation.primary_scenario must have scenario_role=primary")
        if not any(item.scenario_role == "stress" for item in scenarios):
            raise ValueError("Rules v2+ requires at least one stress scenario")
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
        strict=parse_strict_bool(data.get("strict", True), field_name="data.strict"),
        decision_rule_set=str(decision.get("rule_set", "etf_admission_rules_v1")),
        fail_closed=parse_strict_bool(
            decision.get("fail_closed", True), field_name="decision.fail_closed"
        ),
        lockbox_available=parse_strict_bool(
            decision.get("lockbox_available", False), field_name="decision.lockbox_available"
        ),
        periods=periods,
        require_bundle_manifest=parse_strict_bool(
            data.get("require_bundle_manifest", False),
            field_name="data.require_bundle_manifest",
        ),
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
        required=parse_strict_bool(raw.get("required", False), field_name="strategies[].required"),
        enabled=parse_strict_bool(raw.get("enabled", True), field_name="strategies[].enabled"),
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
        min_commission=float(raw.get("min_commission", 0.0)),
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
        allow_renormalize_after_reject=parse_strict_bool(
            raw.get("allow_renormalize_after_reject", False),
            field_name="scenarios[].allow_renormalize_after_reject",
        ),
        policy_id=str(raw.get("policy_id", "etf_execution_policy")),
        policy_version=str(raw.get("policy_version", "1.0")),
        max_abs_premium_discount_bps=(
            float(raw["max_abs_premium_discount_bps"])
            if raw.get("max_abs_premium_discount_bps") is not None
            else None
        ),
        allow_stale_underlying=parse_strict_bool(
            raw.get("allow_stale_underlying", False),
            field_name="scenarios[].allow_stale_underlying",
        ),
        auto_size_down_for_fees=parse_strict_bool(
            raw.get("auto_size_down_for_fees", True),
            field_name="scenarios[].auto_size_down_for_fees",
        ),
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
