"""Versioned ETF admission rule definitions and loader."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

V2_OR_NEWER_RULE_SETS: frozenset[str] = frozenset(
    {
        "etf_decision_rules/2.0",
        "etf_decision_rules/3.0",
    }
)


def is_v2_or_newer_rules(rule_set_id: str) -> bool:
    """Return True when rule_set_id uses the v2+ decision-rule contract."""
    return str(rule_set_id) in V2_OR_NEWER_RULE_SETS


DEFAULT_RULES: dict[str, Any] = {
    "rule_set_id": "etf_decision_rules/2.0",
    "metrics_version": "etf_metrics/2.0",
    "product_policies": {
        "domestic_equity": {
            "tracking_error_promote": 0.10,
            "tracking_error_reject": 0.15,
            "tracking_required": True,
        },
        "bond": {
            "tracking_error_promote": 0.05,
            "tracking_error_reject": 0.10,
            "tracking_required": True,
        },
        "money": {
            "tracking_error_promote": 0.02,
            "tracking_error_reject": 0.05,
            "tracking_required": True,
        },
        "commodity": {"tracking_required": False},
        "cross_border": {"tracking_required": True, "stale_underlying_required": True},
        "reit": {"tracking_required": True},
    },
    "common_paper_gates": {
        "validation_min_sessions": 126,
        "lockbox_min_sessions": 63,
        "fill_ratio_promote": 0.50,
        "fill_ratio_watch": 0.30,
        "drift_p95_promote": 0.25,
        "drift_p95_reject": 0.40,
        "max_drawdown_promote": -0.40,
        "max_drawdown_reject": -0.50,
    },
    "evaluation_profiles": {
        "trend_rotation": {
            "validation_excess_promote": -0.02,
            "validation_excess_reject": -0.08,
            "lockbox_excess_promote": 0.0,
            "lockbox_excess_reject": -0.05,
            "lockbox_sharpe_promote": 0.30,
            "lockbox_sharpe_reject": 0.0,
            "stress_return_promote": -0.05,
            "stress_return_reject": -0.15,
        },
        "timing_overlay": {
            "risk_off_days": 20,
            "risk_off_episodes": 2,
            "delta_sharpe_promote": -0.10,
            "delta_sharpe_reject": -0.50,
            "return_sacrifice_promote": 0.05,
            "return_sacrifice_reject": 0.10,
            "risk_off_multiplier": 0.50,
            "switches_per_year_promote": 12,
            "switches_per_year_reject": 24,
        },
        "diversifier": {
            "delta_sharpe_promote": 0.0,
            "delta_sharpe_reject": -0.10,
            "delta_drawdown_promote": -0.01,
            "delta_drawdown_reject": -0.05,
            "same_crash_promote": 0.50,
            "same_crash_reject": 0.70,
            "index_overlap_promote": 0.70,
            "index_overlap_reject": 0.85,
        },
        "relative_value": {
            "coverage_promote": 0.99,
            "coverage_block": 0.95,
            "episodes_promote": 20,
            "closure_d5_promote": 0.50,
            "closure_d5_reject": 0.30,
            "closure_days_promote": 3,
            "closure_days_reject": 5,
            "adverse_promote": -0.08,
            "adverse_reject": -0.15,
            "stress_return_promote": -0.005,
            "stress_return_reject": None,
        },
        "intraday_execution": {
            "timestamp_coverage": 0.999,
            "trades": 50,
            "stress_alpha": -0.005,
        },
    },
    "forward_gates": {
        "notice_sessions": 20,
        "review_sessions": 60,
        "upgrade_sessions": 120,
        "drawdown_degrade": -0.40,
        "drawdown_kill": -0.50,
        "data_validity_min": 0.98,
    },
    "recommended_paper_allocations": {
        "trend_rotation": 0.10,
        "timing_overlay": 0.05,
        "diversifier": 0.10,
        "relative_value": 0.05,
        "intraday_execution": 0.02,
    },
}


_RESULT_SEVERITY: dict[str, int] = {
    "NOT_APPLICABLE": 0,
    "PASS": 1,
    "INSUFFICIENT": 2,
    "WATCH": 3,
    "REJECT": 4,
    "BLOCKED": 5,
}


@dataclass(frozen=True)
class RuleSet:
    rule_set_id: str
    metrics_version: str
    product_policies: dict[str, Any]
    common_paper_gates: dict[str, Any]
    evaluation_profiles: dict[str, Any]
    forward_gates: dict[str, Any]
    recommended_paper_allocations: dict[str, float]
    raw: dict[str, Any]
    sha256: str

    def payload(self) -> dict[str, Any]:
        return dict(self.raw)


def load_rules(
    project_root: Path | None = None, rule_set_id: str = "etf_decision_rules/2.0"
) -> RuleSet:
    """Load a ruleset by immutable id; missing project files use safe defaults."""
    raw: dict[str, Any] | None = None
    if project_root is not None:
        config_root = (project_root / "config").resolve()
        path = (config_root / rule_set_id / "rules.yaml").resolve()
        if not path.is_relative_to(config_root):
            raise ValueError(f"invalid rule_set_id path traversal: {rule_set_id}")
        if not path.exists():
            alt_path = (config_root / f"{rule_set_id.replace('/', '_')}.yaml").resolve()
            if not alt_path.is_relative_to(config_root):
                raise ValueError(f"invalid rule_set_id path traversal: {rule_set_id}")
            path = alt_path
        if path.exists():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError("ruleset must be a mapping")
            raw = loaded
    payload = _deep_merge(DEFAULT_RULES, raw or {})
    payload["rule_set_id"] = rule_set_id
    encoded = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False).encode()
    return RuleSet(
        rule_set_id=rule_set_id,
        metrics_version=str(payload["metrics_version"]),
        product_policies=dict(payload["product_policies"]),
        common_paper_gates=dict(payload["common_paper_gates"]),
        evaluation_profiles=dict(payload["evaluation_profiles"]),
        forward_gates=dict(payload["forward_gates"]),
        recommended_paper_allocations={
            str(key): float(value)
            for key, value in payload["recommended_paper_allocations"].items()
        },
        raw=payload,
        sha256=hashlib.sha256(encoded).hexdigest(),
    )


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result
