"""Admission v3.0 unified gate orchestrator, rule loader, and certificate schema.

Connects the four additive v3 admission gates without duplicating their configs:
- G1: ``etf_strategy_admission.data.splice`` (index total-return splicing & stress windows)
- G2: ``etf_strategy_admission.review.lookthrough`` (full-history look-through overlap)
- G3: ``etf_strategy_admission.review.residual`` (multivariate residual Sharpe & tail corr)
- G4: ``etf_strategy_admission.review.counterfactual`` (low-rate haircut & LOAO stress)
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
import yaml

from ..core.metrics import TRADING_DAYS_PER_YEAR
from ..data.splice import (
    DEFAULT_ANNUAL_DRAG_BPS,
    DEFAULT_STRESS_WINDOWS,
    FLAG_PROXY_UNVERIFIED,
    SpliceConfig,
    StressWindowSpec,
    evaluate_g1_splice_stress,
)
from .counterfactual import CounterfactualConfig, evaluate_g4_counterfactual
from .lookthrough import LookthroughConfig, evaluate_g2_lookthrough
from .portfolio import _normalize_trade_date
from .residual import ResidualConfig, evaluate_g3_residual

Verdict = Literal["PROMOTE", "WATCH", "REJECT", "BLOCKED"]

SCHEMA_VERSION_V3 = "admission_v3_certificate/1.0"
DEFAULT_RULE_SET_ID_V3 = "etf_decision_rules/3.0"


def _json_safe(value: Any) -> Any:
    """Recursively convert values into strictly JSON-serializable Python types."""
    if value is None:
        return None
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, np.ndarray):
        return [_json_safe(item) for item in value.tolist()]
    if isinstance(value, pd.Series):
        return [_json_safe(item) for item in value.tolist()]
    if isinstance(value, set):
        return sorted((_json_safe(item) for item in value), key=lambda x: str(x))
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if pd.isna(value):
        return None
    return str(value)


@dataclass(frozen=True)
class AdmissionV3Certificate:
    """Immutable admission v3.0 certificate with strict JSON-safe serialization."""

    strategy_id: str
    rule_set_id: str
    verdict: Verdict
    pass_gate: bool
    gate_results: dict[str, dict[str, Any]]
    flags: list[str] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION_V3

    def __post_init__(self) -> None:
        if self.verdict not in {"PROMOTE", "WATCH", "REJECT", "BLOCKED"}:
            raise ValueError(f"invalid verdict: {self.verdict}")
        if self.pass_gate != (self.verdict == "PROMOTE"):
            raise ValueError("pass_gate must be True iff verdict == 'PROMOTE'")

    def to_dict(self) -> dict[str, Any]:
        """Return a strictly JSON-safe dictionary representation."""
        return _json_safe(
            {
                "schema_version": self.schema_version,
                "strategy_id": self.strategy_id,
                "rule_set_id": self.rule_set_id,
                "verdict": self.verdict,
                "pass_gate": self.pass_gate,
                "gate_results": self.gate_results,
                "flags": list(self.flags),
                "summary": self.summary,
            }
        )


def _require_mapping(parent: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    raw = parent.get(key)
    if not isinstance(raw, Mapping):
        raise ValueError(f"missing or invalid mapping section: {key}")
    return raw


def load_v3_rules(path: str | Path) -> dict[str, Any]:
    """Parse ``admission_gates_v3`` from a v3.0 rules YAML into typed gate configs."""
    resolved = Path(path)
    if resolved.is_dir():
        resolved = resolved / "rules.yaml"
    if not resolved.exists():
        raise FileNotFoundError(f"rules file not found: {resolved}")

    loaded = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, Mapping):
        raise ValueError("rules YAML root must be a mapping")

    gates = _require_mapping(loaded, "admission_gates_v3")
    g1_raw = _require_mapping(gates, "g1_index_splice")
    g2_raw = _require_mapping(gates, "g2_lookthrough_overlap")
    g3_raw = _require_mapping(gates, "g3_residual_orthogonality")
    g4_raw = _require_mapping(gates, "g4_counterfactual_stress")

    raw_windows = g1_raw.get("stress_windows")
    if isinstance(raw_windows, list) and raw_windows:
        windows = tuple(
            StressWindowSpec(
                window_id=str(w["window_id"]),
                start=str(w["start"]),
                end=str(w["end"]),
                max_mdd_defensive=float(w["max_mdd_defensive"]),
                max_mdd_offensive=float(w["max_mdd_offensive"]),
            )
            for w in raw_windows
        )
    else:
        windows = DEFAULT_STRESS_WINDOWS

    raw_drag = g1_raw.get("annual_drag_bps")
    drag_map = (
        {str(k): float(v) for k, v in raw_drag.items()}
        if isinstance(raw_drag, Mapping)
        else dict(DEFAULT_ANNUAL_DRAG_BPS)
    )

    g1_cfg = SpliceConfig(
        annual_drag_bps=drag_map,
        require_proxy_for_late_listing=bool(g1_raw.get("require_proxy_for_late_listing", True)),
        max_splice_mdd_degradation=float(g1_raw.get("max_splice_mdd_degradation", -0.08)),
        max_anchor_gap_days=int(g1_raw.get("max_anchor_gap_days", 5)),
        reference_start_date=str(g1_raw.get("reference_start_date", "2015-01-01")),
        synthetic_amount=float(g1_raw.get("synthetic_amount", 1e9)),
        stress_windows=windows,
    )

    g2_cfg = LookthroughConfig(
        time_avg_overlap_promote=float(g2_raw.get("time_avg_overlap_promote", 0.50)),
        time_avg_overlap_reject=float(g2_raw.get("time_avg_overlap_reject", 0.65)),
        stress_overlap_promote=float(g2_raw.get("stress_overlap_promote", 0.55)),
        stress_overlap_reject=float(g2_raw.get("stress_overlap_reject", 0.70)),
        crowded_tailwind_buckets=tuple(
            str(b)
            for b in (
                g2_raw.get("crowded_tailwind_buckets")
                if g2_raw.get("crowded_tailwind_buckets") is not None
                else ("CN_LONG_BOND", "GOLD", "US_CROSS_BORDER")
            )
            or ()
        ),
        crowded_bucket_max_avg_weight=float(g2_raw.get("crowded_bucket_max_avg_weight", 0.65)),
        core_stress_drawdown_threshold=float(g2_raw.get("core_stress_drawdown_threshold", -0.02)),
    )

    g3_cfg = ResidualConfig(
        residual_sharpe_promote=float(g3_raw.get("residual_sharpe_promote", 0.40)),
        residual_sharpe_reject=float(g3_raw.get("residual_sharpe_reject", 0.25)),
        max_r_squared=float(g3_raw.get("max_r_squared", 0.45)),
        r_squared_reject=float(g3_raw.get("r_squared_reject", 0.60)),
        tail_quantile=float(g3_raw.get("tail_quantile", 0.10)),
        tail_corr_promote=float(g3_raw.get("tail_corr_promote", 0.35)),
        tail_corr_reject=float(g3_raw.get("tail_corr_reject", 0.55)),
        marginal_weight=float(g3_raw.get("marginal_weight", 0.10)),
        marginal_delta_sharpe_promote=float(g3_raw.get("marginal_delta_sharpe_promote", 0.05)),
        marginal_delta_mdd_promote=float(g3_raw.get("marginal_delta_mdd_promote", 0.008)),
        annualization_days=int(g3_raw.get("annualization_days", TRADING_DAYS_PER_YEAR)),
        newey_west_lags=int(g3_raw.get("newey_west_lags", 5)),
        oos_years=int(g3_raw.get("oos_years", 5)),
    )

    g4_cfg = CounterfactualConfig(
        bond_drift_haircut_bps_base=float(g4_raw.get("bond_drift_haircut_bps_base", -200.0)),
        bond_drift_haircut_bps_severe=float(g4_raw.get("bond_drift_haircut_bps_severe", -300.0)),
        cash_drift_haircut_bps=float(g4_raw.get("cash_drift_haircut_bps", -100.0)),
        rate_spike_bps=float(g4_raw.get("rate_spike_bps", 80.0)),
        rate_spike_duration_days=int(g4_raw.get("rate_spike_duration_days", 60)),
        default_long_bond_duration=float(g4_raw.get("default_long_bond_duration", 7.5)),
        min_sharpe_after_base_haircut=float(g4_raw.get("min_sharpe_after_base_haircut", 0.50)),
        min_cagr_after_base_haircut=float(g4_raw.get("min_cagr_after_base_haircut", 0.015)),
        loao_buckets=tuple(
            str(b)
            for b in (
                g4_raw.get("loao_buckets")
                if g4_raw.get("loao_buckets") is not None
                else ("GOLD", "US_CROSS_BORDER", "CN_LONG_BOND")
            )
            or ()
        ),
        loao_max_sharpe_drop_ratio=float(g4_raw.get("loao_max_sharpe_drop_ratio", 0.50)),
        loao_min_oos_sharpe=float(g4_raw.get("loao_min_oos_sharpe", 0.30)),
        annualization_days=int(g4_raw.get("annualization_days", TRADING_DAYS_PER_YEAR)),
    )

    core_engine_ids = [str(s) for s in (gates.get("core_engine_ids") or ())]

    return {
        "rule_set_id": str(loaded.get("rule_set_id", DEFAULT_RULE_SET_ID_V3)),
        "metrics_version": str(loaded.get("metrics_version", "etf_metrics/2.0")),
        "core_engine_ids": core_engine_ids,
        "g1_index_splice": g1_cfg,
        "g2_lookthrough_overlap": g2_cfg,
        "g3_residual_orthogonality": g3_cfg,
        "g4_counterfactual_stress": g4_cfg,
        "raw": _json_safe(dict(gates)),
    }


def aggregate_v3_verdict(
    g1_res: Mapping[str, Any],
    g2_res: Mapping[str, Any],
    g3_res: Mapping[str, Any],
    g4_res: Mapping[str, Any],
    *,
    strategy_id: str,
    rule_set_id: str = DEFAULT_RULE_SET_ID_V3,
    is_core_candidate: bool = True,
) -> AdmissionV3Certificate:
    """Aggregate G1-G4 results into a deterministic AdmissionV3Certificate.

    Precedence rules (fail closed on unknown status):
    - Any gate status == BLOCKED -> BLOCKED
    - Else any gate status == REJECT -> REJECT
    - Else any gate status != PASS -> WATCH
    - Else all gates PASS -> PROMOTE
    - If ``PROXY_UNVERIFIED`` is present and ``is_core_candidate`` is True, verdict
      is capped at ``WATCH`` (cannot PROMOTE to core).
    """
    gate_map = {
        "G1": dict(g1_res),
        "G2": dict(g2_res),
        "G3": dict(g3_res),
        "G4": dict(g4_res),
    }

    statuses = {key: str(res.get("status", "WATCH")).upper() for key, res in gate_map.items()}
    flags: list[str] = []
    for res in gate_map.values():
        raw_flags = res.get("flags", [])
        if isinstance(raw_flags, (list, tuple, set)):
            for fl in raw_flags:
                flags.append(str(fl))
    dedup_flags = list(dict.fromkeys(flags))

    if any(st == "BLOCKED" for st in statuses.values()):
        verdict: Verdict = "BLOCKED"
    elif any(st == "REJECT" for st in statuses.values()):
        verdict = "REJECT"
    elif any(st != "PASS" for st in statuses.values()):
        verdict = "WATCH"
    else:
        verdict = "PROMOTE"

    if is_core_candidate and FLAG_PROXY_UNVERIFIED in dedup_flags and verdict == "PROMOTE":
        verdict = "WATCH"

    summary: dict[str, Any] = {
        "gate_statuses": statuses,
        "pass_count": sum(1 for st in statuses.values() if st == "PASS"),
        "watch_count": sum(1 for st in statuses.values() if st == "WATCH"),
        "reject_count": sum(1 for st in statuses.values() if st == "REJECT"),
        "blocked_count": sum(1 for st in statuses.values() if st == "BLOCKED"),
        "is_core_candidate": bool(is_core_candidate),
    }

    return AdmissionV3Certificate(
        strategy_id=strategy_id,
        rule_set_id=rule_set_id,
        verdict=verdict,
        pass_gate=(verdict == "PROMOTE"),
        gate_results=_json_safe(gate_map),
        flags=dedup_flags,
        summary=summary,
    )


def evaluate_admission_v3(
    *,
    strategy_id: str,
    spliced_daily: pd.DataFrame,
    candidate_holdings: pd.DataFrame,
    core_daily_by_id: dict[str, pd.DataFrame],
    core_holdings_by_id: dict[str, pd.DataFrame],
    bucket_map: dict[str, str],
    etf_only_daily: pd.DataFrame | None = None,
    proxy_receipt: dict[str, object] | None = None,
    asset_returns: pd.DataFrame | None = None,
    clone_group_map: dict[str, str] | None = None,
    core_weights: dict[str, float] | None = None,
    strategy_profile: str = "defensive",
    is_core_candidate: bool = True,
    is_single_asset_satellite: bool = False,
    v3_rules: Mapping[str, Any] | None = None,
) -> AdmissionV3Certificate:
    """Run all four v3 admission gates (G1-G4) and return an AdmissionV3Certificate."""
    rules_map = v3_rules or {}
    rule_set_id = str(rules_map.get("rule_set_id", DEFAULT_RULE_SET_ID_V3))
    g1_cfg = rules_map.get("g1_index_splice") or SpliceConfig()
    g2_cfg = rules_map.get("g2_lookthrough_overlap") or LookthroughConfig()
    g3_cfg = rules_map.get("g3_residual_orthogonality") or ResidualConfig()
    g4_cfg = rules_map.get("g4_counterfactual_stress") or CounterfactualConfig()

    g1_res = evaluate_g1_splice_stress(
        spliced_daily=spliced_daily,
        etf_only_daily=etf_only_daily,
        strategy_profile=strategy_profile,
        proxy_receipt=proxy_receipt or {},
        config=g1_cfg,
    )

    core_returns_wide: pd.DataFrame | None = None
    if core_daily_by_id:
        series_map: dict[str, pd.Series] = {}
        for cid, cdf in core_daily_by_id.items():
            if not cdf.empty and "trade_date" in cdf.columns and "net_return" in cdf.columns:
                tmp = cdf[["trade_date", "net_return"]].copy()
                tmp["trade_date"] = _normalize_trade_date(tmp["trade_date"])
                tmp = tmp.dropna(subset=["trade_date"]).drop_duplicates("trade_date", keep="last")
                series_map[cid] = pd.Series(
                    pd.to_numeric(tmp["net_return"], errors="coerce").to_numpy(dtype=float),
                    index=pd.DatetimeIndex(tmp["trade_date"]),
                )
        if series_map:
            core_returns_wide = pd.DataFrame(series_map).sort_index()

    calendar_dates: pd.DatetimeIndex | None = None
    if not spliced_daily.empty:
        if "trade_date" in spliced_daily.columns:
            norm_cal = _normalize_trade_date(spliced_daily["trade_date"]).dropna().unique()
            if len(norm_cal) > 0:
                calendar_dates = pd.DatetimeIndex(sorted(norm_cal), name="trade_date")
        elif isinstance(spliced_daily.index, pd.DatetimeIndex):
            norm_cal = (
                _normalize_trade_date(pd.Series(spliced_daily.index, index=spliced_daily.index))
                .dropna()
                .unique()
            )
            if len(norm_cal) > 0:
                calendar_dates = pd.DatetimeIndex(sorted(norm_cal), name="trade_date")

    g2_res = evaluate_g2_lookthrough(
        candidate_holdings=candidate_holdings,
        core_holdings_by_id=core_holdings_by_id,
        core_daily_returns=core_returns_wide,
        bucket_map=bucket_map,
        clone_group_map=clone_group_map,
        config=g2_cfg,
        calendar_dates=calendar_dates,
    )

    g3_res = evaluate_g3_residual(
        candidate_daily=spliced_daily,
        core_daily_by_id=core_daily_by_id,
        core_weights=core_weights,
        config=g3_cfg,
    )

    g4_res = evaluate_g4_counterfactual(
        daily_returns=spliced_daily,
        holdings=candidate_holdings,
        asset_returns=asset_returns,
        bucket_map=bucket_map,
        is_single_asset_satellite=is_single_asset_satellite,
        config=g4_cfg,
    )

    return aggregate_v3_verdict(
        g1_res,
        g2_res,
        g3_res,
        g4_res,
        strategy_id=strategy_id,
        rule_set_id=rule_set_id,
        is_core_candidate=is_core_candidate,
    )
