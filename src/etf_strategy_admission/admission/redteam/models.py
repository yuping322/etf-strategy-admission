"""Data contracts and policy loader for the 5-step red-team overfitting & viability audit."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

REDTEAM_POLICY_SCHEMA = "etf_redteam_policy/1.0"
GateStatus = Literal["PASS", "CONDITIONAL_PASS", "REJECT", "FAIL_CLOSED"]
GateId = Literal["INVARIANTS", "RT-1", "RT-2", "RT-3", "RT-4", "RT-5"]


@dataclass(frozen=True)
class ParamSpec:
    """Declarative numerical parameter specification for ±20%/±50% cliff perturbation."""

    name: str
    default: int | float
    min_val: int | float
    max_val: int | float
    kind: Literal["int", "float"] = "float"

    def perturb(self, factor: float) -> int | float:
        raw = float(self.default) * float(factor)
        clamped = max(float(self.min_val), min(float(self.max_val), raw))
        if self.kind == "int":
            return int(round(clamped))
        return round(clamped, 8)


@dataclass(frozen=True)
class CrisisWindow:
    name: str
    start: str
    end: str


@dataclass(frozen=True)
class TradeRecord:
    """Aggregated round-trip position trade extracted from target weights and prices."""

    symbol: str
    entry_date: str
    exit_date: str
    holding_days: int
    avg_weight: float
    pnl_contrib: float


@dataclass(frozen=True)
class CheckResult:
    """Result of an individual red-team gate or invariant check."""

    gate_id: GateId
    status: GateStatus
    metrics: dict[str, float] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    artifacts: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status in ("PASS", "CONDITIONAL_PASS")


@dataclass(frozen=True)
class RedTeamPolicy:
    """Parsed and validated `config/redteam_policy.yaml`."""

    schema_version: str
    strict_fail_closed: bool
    max_weight_sum: float
    min_weight: float
    min_warmup_trading_days: int
    substitutions: dict[str, tuple[str, ...]]
    expanded_pool_name: str
    static_bench_mode: str
    static_bench_cost_bps: float
    min_alpha_vs_static_ann: float
    min_expanded_pool_excess_ann: float
    max_single_drop_sharpe_decay: float
    reject_placeholder_listing_dates: tuple[str, ...]
    crisis_windows: tuple[CrisisWindow, ...]
    max_unlisted_stealth_cash_ratio: float
    require_proxy_splice: bool
    max_post_splice_mdd_worsen: float
    perturbation_factors: tuple[float, ...]
    min_perturbation_pass_rate: float
    max_neighbor_sharpe_cliff: float
    exclude_top_k_trades: int
    min_ex_top2_ann_return: float
    min_ex_top2_tstat: float
    macro_shocks: dict[str, dict[str, float]]
    min_macro_shock_sharpe: float
    high_friction_bps_per_side: float
    min_high_friction_sharpe: float
    bootstrap_iterations: int
    bootstrap_block_days: int
    bootstrap_seed: int
    bootstrap_quantiles: tuple[float, ...]
    max_boot95_mdd: float
    core_baselines: tuple[str, ...]
    weight_grid: tuple[float, ...]
    require_all_cells: bool
    min_delta_calmar: float
    max_delta_crisis_corr: float
    max_delta_boot95_mdd: float


@dataclass(frozen=True)
class RedTeamVerdict:
    """Final read-only verdict emitted by the 5-step red-team audit."""

    strategy_id: str
    policy_version: str
    final_status: GateStatus
    checks: dict[str, CheckResult]
    reasons: tuple[str, ...]
    runtime_guardrails: dict[str, float]

    @property
    def passed(self) -> bool:
        return self.final_status in ("PASS", "CONDITIONAL_PASS")

    def to_passport_block(self) -> dict[str, Any]:
        """Serialize red-team verdict for embedding in `etf_strategy_passport/1.0`."""

        def _safe_float(val: float) -> float | None:
            fv = float(val)
            return round(fv, 6) if math.isfinite(fv) else None

        return {
            "policy_version": self.policy_version,
            "final_status": self.final_status,
            "reasons": list(self.reasons),
            "runtime_guardrails": {
                k: _safe_float(v) for k, v in sorted(self.runtime_guardrails.items())
            },
            "checks": {
                gate_id: {
                    "status": res.status,
                    "reasons": list(res.reasons),
                    "metrics": {mk: _safe_float(mv) for mk, mv in sorted(res.metrics.items())},
                }
                for gate_id, res in sorted(self.checks.items())
            },
        }


VALID_STATIC_BENCH_MODES: frozenset[str] = frozenset(
    {"equal_weight_monthly_rebalance", "same_avg_weight_monthly_rebalance"}
)


def _validate_static_bench_mode(raw: Any) -> str:
    mode = str(raw).strip()
    if mode not in VALID_STATIC_BENCH_MODES:
        raise ValueError(
            f"unsupported rt1_pool_bias.static_benchmark.mode: {mode!r}; "
            f"expected one of {sorted(VALID_STATIC_BENCH_MODES)}"
        )
    return mode


def load_redteam_policy(path: str | Path) -> RedTeamPolicy:
    """Load and strictly validate a `etf_redteam_policy/1.0` YAML file."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("redteam policy YAML must be a mapping")
    schema = str(raw.get("schema_version", ""))
    if schema != REDTEAM_POLICY_SCHEMA:
        raise ValueError(
            f"unsupported redteam policy schema_version={schema!r}; "
            f"expected {REDTEAM_POLICY_SCHEMA}"
        )

    inv = raw.get("invariants", {})
    rt1 = raw.get("rt1_pool_bias", {})
    rt1_th = rt1.get("thresholds", {})
    rt2 = raw.get("rt2_listing_audit", {})
    rt3 = raw.get("rt3_param_and_concentration", {})
    rt4 = raw.get("rt4_macro_friction_bootstrap", {})
    rt4_boot = rt4.get("bootstrap", {})
    rt5 = raw.get("rt5_marginal_contribution", {})

    subs = {str(k): tuple(str(x) for x in v) for k, v in dict(rt1.get("substitutions", {})).items()}
    crisis_windows = tuple(
        CrisisWindow(name=str(w["name"]), start=str(w["start"]), end=str(w["end"]))
        for w in rt2.get("crisis_windows", [])
    )
    macro_shocks = {
        str(sname): {str(b): float(drift) for b, drift in dict(buckets).items()}
        for sname, buckets in dict(rt4.get("macro_shocks", {})).items()
    }

    return RedTeamPolicy(
        schema_version=schema,
        strict_fail_closed=bool(raw.get("strict_fail_closed", True)),
        max_weight_sum=float(inv.get("max_weight_sum", 1.000001)),
        min_weight=float(inv.get("min_weight", -1e-9)),
        min_warmup_trading_days=int(inv.get("min_warmup_trading_days", 60)),
        substitutions=subs,
        expanded_pool_name=str(rt1.get("expanded_pool_name", "stress_expanded_50etf_pool")),
        static_bench_mode=_validate_static_bench_mode(
            rt1.get("static_benchmark", {}).get("mode", "same_avg_weight_monthly_rebalance")
        ),
        static_bench_cost_bps=float(rt1.get("static_benchmark", {}).get("cost_bps_per_side", 5.0)),
        min_alpha_vs_static_ann=float(rt1_th.get("min_alpha_vs_static_ann", 0.005)),
        min_expanded_pool_excess_ann=float(rt1_th.get("min_expanded_pool_excess_ann", 0.0)),
        max_single_drop_sharpe_decay=float(rt1_th.get("max_single_drop_sharpe_decay", 0.45)),
        reject_placeholder_listing_dates=tuple(
            str(d)
            for d in rt2.get("reject_placeholder_listing_dates", ["2015-01-01", "1970-01-01"])
        ),
        crisis_windows=crisis_windows,
        max_unlisted_stealth_cash_ratio=float(rt2.get("max_unlisted_stealth_cash_ratio", 0.15)),
        require_proxy_splice=bool(rt2.get("require_proxy_splice", True)),
        max_post_splice_mdd_worsen=float(rt2.get("max_post_splice_mdd_worsen", 0.05)),
        perturbation_factors=tuple(
            float(x) for x in rt3.get("perturbation_factors", [0.5, 0.8, 1.2, 1.5])
        ),
        min_perturbation_pass_rate=float(rt3.get("min_perturbation_pass_rate", 0.70)),
        max_neighbor_sharpe_cliff=float(rt3.get("max_neighbor_sharpe_cliff", 0.35)),
        exclude_top_k_trades=int(rt3.get("exclude_top_k_trades", 2)),
        min_ex_top2_ann_return=float(rt3.get("min_ex_top2_ann_return", 0.0)),
        min_ex_top2_tstat=float(rt3.get("min_ex_top2_tstat", 1.50)),
        macro_shocks=macro_shocks,
        min_macro_shock_sharpe=float(rt4.get("min_macro_shock_sharpe", 0.25)),
        high_friction_bps_per_side=float(rt4.get("high_friction_bps_per_side", 20.0)),
        min_high_friction_sharpe=float(rt4.get("min_high_friction_sharpe", 0.40)),
        bootstrap_iterations=int(rt4_boot.get("iterations", 1000)),
        bootstrap_block_days=int(rt4_boot.get("block_days", 20)),
        bootstrap_seed=int(rt4_boot.get("seed", 20261222)),
        bootstrap_quantiles=tuple(float(q) for q in rt4_boot.get("quantiles", [0.95, 0.99])),
        max_boot95_mdd=float(rt4_boot.get("max_boot95_mdd", 0.25)),
        core_baselines=tuple(str(b) for b in rt5.get("core_baselines", ["STEADY_2", "GROWTH_1"])),
        weight_grid=tuple(float(w) for w in rt5.get("weight_grid", [0.15, 0.20, 0.25])),
        require_all_cells=bool(rt5.get("require_all_cells", True)),
        min_delta_calmar=float(rt5.get("min_delta_calmar", 0.001)),
        max_delta_crisis_corr=float(rt5.get("max_delta_crisis_corr", -0.001)),
        max_delta_boot95_mdd=float(rt5.get("max_delta_boot95_mdd", 0.0)),
    )
