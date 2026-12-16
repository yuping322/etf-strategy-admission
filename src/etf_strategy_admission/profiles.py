"""Frozen strategy profile loading and validation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .artifacts import sha256_json

_ALLOWED_PROFILE_KEYS = frozenset(
    {
        "schema_version",
        "strategy_id",
        "strategy_version",
        "profile_id",
        "universe",
        "signal",
        "rebalance",
        "risk_budget",
        "execution_policy",
        "required_datasets",
        "required_history_sessions",
    }
)

_ALLOWED_RISK_BUDGET_KEYS = frozenset(
    {
        "max_portfolio_weight",
        "max_single_etf_weight",
        "max_sleeve_weight",
        "max_underlying_index_weight",
        "max_monthly_turnover",
        "max_total_exposure",
    }
)

_WEIGHT_CAP_KEYS = frozenset(
    {
        "max_portfolio_weight",
        "max_single_etf_weight",
        "max_sleeve_weight",
        "max_underlying_index_weight",
        "max_total_exposure",
    }
)


@dataclass(frozen=True)
class StrategyProfile:
    strategy_id: str
    strategy_version: str
    profile_id: str
    raw: dict[str, Any]
    sha256: str

    @property
    def required_datasets(self) -> tuple[str, ...]:
        values = self.raw.get("required_datasets", [])
        return tuple(str(item) for item in values) if isinstance(values, list) else ()

    @property
    def required_history_sessions(self) -> dict[str, int]:
        """Profile-specific warm-up requirements keyed by logical dataset."""
        values = self.raw.get("required_history_sessions", {})
        if not isinstance(values, dict):
            return {}
        return {str(name): int(count) for name, count in values.items()}


def load_profile(
    path: str | Path,
    *,
    strategy_id: str,
    strategy_version: str,
    profile_id: str,
) -> StrategyProfile:
    profile_path = Path(path)
    raw = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != "etf_strategy_profile/1.0":
        raise ValueError(f"unsupported strategy profile schema: {profile_path}")
    unknown_keys = sorted(set(raw) - _ALLOWED_PROFILE_KEYS)
    if unknown_keys:
        raise ValueError(f"strategy profile unknown fields {unknown_keys}: {profile_path}")
    expected = {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "profile_id": profile_id,
    }
    for key, value in expected.items():
        if str(raw.get(key, "")) != value:
            raise ValueError(f"strategy profile {key} mismatch: {profile_path}")
    for key in ("universe", "signal", "rebalance", "risk_budget", "execution_policy"):
        if key not in raw:
            raise ValueError(f"strategy profile missing {key}: {profile_path}")
    for section in ("signal", "rebalance", "risk_budget", "execution_policy"):
        if not isinstance(raw.get(section), dict):
            raise ValueError(f"strategy profile {section} must be a mapping: {profile_path}")
    risk_budget = raw["risk_budget"]
    unknown_risk = sorted(set(risk_budget) - _ALLOWED_RISK_BUDGET_KEYS)
    if unknown_risk:
        raise ValueError(
            f"strategy profile unknown risk_budget fields {unknown_risk}: {profile_path}"
        )
    for field, value in risk_budget.items():
        if value is None:
            continue
        if isinstance(value, bool):
            raise ValueError(f"strategy profile risk_budget.{field} cannot be bool: {profile_path}")
        numeric = float(value)
        if not math.isfinite(numeric):
            raise ValueError(f"strategy profile risk_budget.{field} must be finite: {profile_path}")
        if field in _WEIGHT_CAP_KEYS and not (0.0 < numeric <= 1.0):
            raise ValueError(
                f"strategy profile risk_budget.{field} must be in (0, 1]: {profile_path}"
            )
        if field == "max_monthly_turnover" and numeric < 0.0:
            raise ValueError(
                f"strategy profile risk_budget.max_monthly_turnover must be non-negative: "
                f"{profile_path}"
            )
    required_datasets = raw.get("required_datasets", [])
    if not isinstance(required_datasets, list) or any(
        not isinstance(item, str) or not item for item in required_datasets
    ):
        raise ValueError(f"strategy profile required_datasets must be a list: {profile_path}")
    history = raw.get("required_history_sessions", {})
    if not isinstance(history, dict) or not _valid_history_mapping(history):
        raise ValueError(
            "strategy profile required_history_sessions must map dataset names to positive "
            f"integers: {profile_path}"
        )
    return StrategyProfile(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        profile_id=profile_id,
        raw=raw,
        sha256=sha256_json(raw),
    )


def _valid_history_mapping(values: dict[Any, Any]) -> bool:
    for name, value in values.items():
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(value, int)
            or isinstance(value, bool)
        ):
            return False
        if value < 1:
            return False
    return True
