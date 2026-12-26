"""Strategy Card loading and validation."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import yaml

from .models import StrategyCard
from .taxonomy import classify_card

_ALLOWED_CARD_KEYS = frozenset(
    {
        "schema_version",
        "strategy_id",
        "version",
        "display_name",
        "status",
        "family",
        "hypothesis",
        "universe",
        "signal_definition",
        "execution",
        "data",
        "evidence",
        "risk_budget",
        "admission",
        "ownership",
        "expected_defects",
        "capabilities",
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


def _canonical_sha256(raw: dict[str, Any]) -> str:
    payload = json.dumps(
        raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_card(raw: dict[str, Any]) -> None:
    unknown_keys = sorted(set(raw) - _ALLOWED_CARD_KEYS)
    if unknown_keys:
        raise ValueError(f"strategy card unknown fields: {unknown_keys}")
    required = {"schema_version", "strategy_id", "version", "display_name", "status", "family"}
    missing = sorted(required - set(raw))
    if missing:
        raise ValueError(f"strategy card missing fields: {missing}")
    identity = str(raw["strategy_id"])
    version = str(raw["version"])
    if not identity or not version:
        raise ValueError("strategy_id and version must be non-empty")
    if raw["schema_version"] != "etf_strategy_card/1.0":
        raise ValueError(f"unsupported card schema: {raw['schema_version']!r}")
    classify_card(raw)
    for section in (
        "hypothesis",
        "universe",
        "signal_definition",
        "execution",
        "data",
        "evidence",
        "risk_budget",
        "admission",
        "ownership",
    ):
        if not isinstance(raw.get(section), dict):
            raise ValueError(f"strategy card section must be a mapping: {section}")
    evidence = raw["evidence"]
    revision = str(evidence.get("external_code_revision", "pending"))
    evidence_id = evidence.get("source_evidence_id")
    equivalence = str(evidence.get("equivalence_status", "pending"))
    if revision.startswith("sha256:") and not evidence_id:
        raise ValueError("evidence.source_evidence_id is required for a fixed external revision")
    if equivalence not in {"pending", "verified", "rejected"}:
        raise ValueError(f"unsupported evidence.equivalence_status: {equivalence!r}")
    if equivalence == "verified" and not str(evidence.get("equivalence_report_path", "")):
        raise ValueError("verified equivalence requires evidence.equivalence_report_path")
    if not raw.get("expected_defects"):
        raise ValueError("strategy card must declare expected_defects")
    execution = raw["execution"]
    primary = execution.get("primary_model")
    if not primary:
        raise ValueError("execution.primary_model is required")
    alternatives = execution.get("alternatives", []) or []
    if not isinstance(alternatives, list):
        raise ValueError("execution.alternatives must be a list")
    risk = raw["risk_budget"]
    unknown_risk = sorted(set(risk) - _ALLOWED_RISK_BUDGET_KEYS)
    if unknown_risk:
        raise ValueError(f"strategy card unknown risk_budget fields: {unknown_risk}")
    for field in (
        "max_portfolio_weight",
        "max_single_etf_weight",
        "max_sleeve_weight",
        "max_underlying_index_weight",
        "max_total_exposure",
    ):
        value = risk.get(field)
        if value is not None:
            if isinstance(value, bool) or not math.isfinite(float(value)):
                raise ValueError(f"risk_budget.{field} must be a finite number")
            if not 0 < float(value) <= 1:
                raise ValueError(f"risk_budget.{field} must be in (0, 1]")
    turnover = risk.get("max_monthly_turnover")
    if turnover is not None:
        if isinstance(turnover, bool) or not math.isfinite(float(turnover)):
            raise ValueError("risk_budget.max_monthly_turnover must be a finite number")
        if float(turnover) < 0:
            raise ValueError("risk_budget.max_monthly_turnover must be non-negative")


def load_card(path: str | Path) -> StrategyCard:
    card_path = Path(path)
    raw = yaml.safe_load(card_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"strategy card must be a mapping: {card_path}")
    validate_card(raw)
    return StrategyCard(
        strategy_id=str(raw["strategy_id"]),
        version=str(raw["version"]),
        display_name=str(raw["display_name"]),
        status=str(raw["status"]),
        family=str(raw["family"]),
        raw=raw,
        sha256=_canonical_sha256(raw),
    )
