"""Immutable runtime specification."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .models import StrategyCard
from .profiles import StrategyProfile

_RISK_CAP_FIELDS = (
    "max_portfolio_weight",
    "max_single_etf_weight",
    "max_sleeve_weight",
    "max_underlying_index_weight",
    "max_monthly_turnover",
    "max_total_exposure",
)

_WEIGHT_CAP_FIELDS = frozenset(
    {
        "max_portfolio_weight",
        "max_single_etf_weight",
        "max_sleeve_weight",
        "max_underlying_index_weight",
        "max_total_exposure",
    }
)


class FrozenDict(dict[str, Any]):
    """Read-only dict subclass preserving isinstance(..., dict) and JSON serialization."""

    def _readonly(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("RuntimeSpec configuration is immutable")

    __setitem__ = _readonly
    __delitem__ = _readonly
    clear = _readonly
    pop = _readonly
    popitem = _readonly
    setdefault = _readonly
    update = _readonly
    __ior__ = _readonly


def _freeze_value(value: Any) -> Any:
    if isinstance(value, FrozenDict):
        return value
    if isinstance(value, Mapping):
        return FrozenDict({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze_value(item) for item in value)
    return value


@dataclass(frozen=True)
class RuntimeSpec:
    strategy_id: str
    strategy_version: str
    card_sha256: str
    family: str
    role: str
    allocation: float
    profile_id: str
    primary_execution_model: str
    allowed_execution_models: frozenset[str]
    max_portfolio_weight: float | None
    max_single_etf_weight: float | None
    max_sleeve_weight: float | None
    max_underlying_weight: float | None
    risk_budget_hash: str
    mode: str
    signal_config: dict[str, Any]
    universe_config: dict[str, Any]
    profile_sha256: str = ""
    data_requirements_sha256: str = ""
    strategy_entrypoint: str = ""
    max_monthly_turnover: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "signal_config", _freeze_value(self.signal_config))
        object.__setattr__(self, "universe_config", _freeze_value(self.universe_config))

    @property
    def runtime_spec_hash(self) -> str:
        payload = {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "card_sha256": self.card_sha256,
            "family": self.family,
            "role": self.role,
            "allocation": self.allocation,
            "profile_id": self.profile_id,
            "risk_budget_hash": self.risk_budget_hash,
            "mode": self.mode,
            "signal_config": self.signal_config,
            "universe_config": self.universe_config,
            "profile_sha256": self.profile_sha256,
            "data_requirements_sha256": self.data_requirements_sha256,
            "strategy_entrypoint": self.strategy_entrypoint,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str, allow_nan=False).encode()
        ).hexdigest()


def build_runtime_spec(
    card: StrategyCard,
    *,
    allocation: float,
    profile_id: str,
    mode: str,
    profile: StrategyProfile | None = None,
    data_requirements_sha256: str = "",
    strategy_entrypoint: str = "",
) -> RuntimeSpec:
    if not math.isfinite(float(allocation)) or allocation < 0 or allocation > 1:
        raise ValueError("allocation must be in [0, 1]")
    profile_raw = profile.raw if profile is not None else {}
    profile_risk = profile_raw.get("risk_budget", {})
    risk = dict(card.risk_budget)
    if isinstance(profile_risk, Mapping):
        unknown_risk_keys = sorted(set(profile_risk) - set(_RISK_CAP_FIELDS))
        if unknown_risk_keys:
            raise ValueError(
                f"unknown risk_budget parameters in profile {profile_id!r}: {unknown_risk_keys}"
            )
        for field, raw_val in profile_risk.items():
            if raw_val is None:
                continue
            if isinstance(raw_val, bool):
                raise ValueError(f"profile risk_budget.{field} must be numeric, not bool")
            prof_val = float(raw_val)
            if not math.isfinite(prof_val):
                raise ValueError(f"profile risk_budget.{field} must be finite")
            if field in _WEIGHT_CAP_FIELDS and not (0.0 < prof_val <= 1.0):
                raise ValueError(f"profile risk_budget.{field} must be in (0, 1]")
            if field == "max_monthly_turnover" and prof_val < 0.0:
                raise ValueError("profile risk_budget.max_monthly_turnover must be non-negative")
            card_raw = card.risk_budget.get(field)
            if card_raw is not None:
                card_val = float(card_raw)
                if prof_val > card_val + 1e-12:
                    raise ValueError(
                        f"profile {profile_id!r} cannot relax card risk_budget.{field} "
                        f"({prof_val} > {card_val}) for {card.strategy_id}"
                    )
        risk.update(profile_risk)
    max_portfolio = risk.get("max_portfolio_weight")
    if max_portfolio is not None and allocation > float(max_portfolio) + 1e-12:
        raise ValueError(f"allocation exceeds card max_portfolio_weight for {card.strategy_id}")
    risk_payload = json.dumps(risk, sort_keys=True, default=str, allow_nan=False)
    return RuntimeSpec(
        strategy_id=card.strategy_id,
        strategy_version=card.version,
        card_sha256=card.sha256,
        family=card.family,
        role=card.requested_role,
        allocation=float(allocation),
        profile_id=profile_id,
        primary_execution_model=card.primary_execution_model,
        allowed_execution_models=card.allowed_execution_models,
        max_portfolio_weight=float(max_portfolio) if max_portfolio is not None else None,
        max_single_etf_weight=_optional_float(risk.get("max_single_etf_weight")),
        max_sleeve_weight=_optional_float(risk.get("max_sleeve_weight")),
        max_underlying_weight=_optional_float(risk.get("max_underlying_index_weight")),
        max_monthly_turnover=_optional_float(risk.get("max_monthly_turnover")),
        risk_budget_hash=hashlib.sha256(risk_payload.encode()).hexdigest(),
        mode=mode,
        signal_config=_merge_signal_config(card.raw.get("signal_definition", {}), profile_raw),
        universe_config=dict(card.raw.get("universe", {})),
        profile_sha256=profile.sha256 if profile is not None else "",
        data_requirements_sha256=data_requirements_sha256,
        strategy_entrypoint=strategy_entrypoint,
    )


def _optional_float(value: Any) -> float | None:
    return float(value) if value is not None else None


def _merge_signal_config(card_signal: Any, profile_raw: Mapping[str, Any]) -> dict[str, Any]:
    signal = dict(card_signal) if isinstance(card_signal, Mapping) else {}
    profile_signal = profile_raw.get("signal", {})
    if isinstance(profile_signal, Mapping):
        signal.update(profile_signal)
    profile_rebalance = profile_raw.get("rebalance", {})
    if isinstance(profile_rebalance, Mapping) and profile_rebalance:
        rebalance = dict(profile_rebalance)
        if "frequency" in rebalance and "type" not in rebalance:
            rebalance["type"] = rebalance.pop("frequency")
        signal["rebalance"] = rebalance
    return signal
