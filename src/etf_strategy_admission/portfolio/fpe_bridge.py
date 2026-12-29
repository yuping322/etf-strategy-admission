"""Bridge between ``etf-strategy-admission`` and ``factor-portfolio-engine`` (FPE).

Provides:
1. Mapping from ADR-007 ETF strategy cards + daily return panels into FPE's
   ``StrategyDataset``, ``StrategyMetadata``, ``RoleEvidence`` and
   ``MacroRegimeSnapshot`` (with E5 Absorption Ratio Z-score systemic coupling
   stress overlay).
2. Direct invocation of FPE's ``StrategyBudgetModel`` (shrinkage covariance,
   empirical CVaR risk cap, family exclusivity, role floors/caps, turnover
   penalty, and MacroController regime scaling) when ``fpe`` is installed.
3. Account-level look-through underlying ETF & sleeve exposure netting with
   hard caps and QDII high-premium circuit-breaker filtering.
"""

from __future__ import annotations

import hashlib
import math
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..cards import load_card
from ..core.metrics import TRADING_DAYS_PER_YEAR
from ..core.parsing import checked_session_index, normalize_trade_date, require_finite_float
from ..portfolio.enhancements import compute_absorption_ratio_zscore
from ..registry import StrategyRegistry
from ..taxonomy import classify_card


@dataclass(frozen=True)
class ETFFPEStrategyDescriptor:
    """Normalized metadata for exporting an ETF strategy into FPE."""

    strategy_id: str
    version: str
    family_id: str
    max_weight: float
    card_sha256: str
    evaluation_profile: str
    qualified_functions: tuple[str, ...]
    archetype: str
    return_sources: tuple[str, ...]


def _map_functions_and_archetype(
    strategy_id: str,
    eval_profile: str,
    strategy_family: str,
) -> tuple[tuple[str, ...], str]:
    sid = strategy_id.lower()
    fam = strategy_family.lower()
    if "macro" in sid or "erp" in sid or "rate" in sid:
        return ("PROTECTION", "DIVERSIFICATION", "RETURN"), "MACRO_TIMING"
    if any(
        k in sid for k in ("hrp", "parity", "all_weather", "vol_managed", "zero_eq")
    ):
        return ("PROTECTION", "DIVERSIFICATION", "RETURN"), "DEFENSIVE_LOWVOL"
    if "lowvol" in sid or "pullback" in sid or "defense" in sid or "bond" in sid:
        return ("PROTECTION", "RETURN"), "DEFENSIVE_LOWVOL"
    if "commodity" in sid or "cta" in sid or "overnight" in sid or eval_profile == "diversifier":
        return ("DIVERSIFICATION", "RETURN"), "BALANCED_ALPHA"
    if "momentum" in fam or "rotation" in fam or eval_profile == "trend_rotation":
        return ("RETURN",), "OFFENSIVE_HIGH_BETA"
    return ("RETURN", "DIVERSIFICATION"), "BALANCED_ALPHA"


def build_etf_fpe_descriptors(
    registry: StrategyRegistry,
    *,
    strategy_ids: Sequence[str] | None = None,
    default_max_weight: float = 0.35,
) -> dict[str, ETFFPEStrategyDescriptor]:
    """Extract FPE-compatible role, family, and regime descriptors from ADR-007 cards."""
    selected = set(strategy_ids) if strategy_ids is not None else None
    out: dict[str, ETFFPEStrategyDescriptor] = {}
    for entry in registry.list():
        if entry.strategy_id.endswith("_fixture"):
            continue
        if selected is not None and entry.strategy_id not in selected:
            continue
        card = load_card(entry.card_path)
        contract = classify_card(card.raw)
        card_sha = hashlib.sha256(entry.card_path.read_bytes()).hexdigest()
        family_id = str(card.raw.get("strategy_family") or contract.profile_id or entry.strategy_id)
        funcs, archetype = _map_functions_and_archetype(
            entry.strategy_id,
            contract.profile_id,
            family_id,
        )
        out[entry.strategy_id] = ETFFPEStrategyDescriptor(
            strategy_id=entry.strategy_id,
            version=entry.version,
            family_id=family_id,
            max_weight=float(default_max_weight),
            card_sha256=card_sha,
            evaluation_profile=contract.profile_id,
            qualified_functions=funcs,
            archetype=archetype,
            return_sources=(entry.strategy_id,),
        )
    return out


def compute_absorption_regime_multiplier(
    asset_returns: pd.DataFrame,
    *,
    corr_window: int = 40,
    fast_window: int = 10,
    slow_window: int = 120,
    z_mid: float = 0.5,
    z_high: float = 1.2,
    mult_mid: float = 0.85,
    mult_high: float = 0.65,
) -> tuple[float, float | None]:
    """Compute E5 Absorption Ratio Z-score and systemic-coupling allocation cap multiplier."""
    ar_z = compute_absorption_ratio_zscore(
        asset_returns,
        corr_window=corr_window,
        fast_window=fast_window,
        slow_window=slow_window,
    )
    if ar_z is None or not math.isfinite(ar_z):
        return 1.0, None
    if ar_z > z_high:
        return float(mult_high), float(ar_z)
    if ar_z > z_mid:
        return float(mult_mid), float(ar_z)
    return 1.0, float(ar_z)



def _default_fpe_solver() -> str:
    """Prefer CLARABEL when cvxpy + clarabel are available, else fall back to SLSQP."""
    try:
        import clarabel  # noqa: F401
        import cvxpy  # noqa: F401
    except ImportError:
        return "SLSQP"
    return "CLARABEL"


def build_fpe_strategy_budget_policy_dict(
    *,
    max_total_allocation: float = 0.95,
    min_cash_weight: float = 0.05,
    max_strategy_weight: float = 0.35,
    risk_aversion: float = 4.0,
    tail_aversion: float = 0.25,
    uncertainty_penalty: float = 1.645,
    weight_change_penalty: float = 0.00005,
    covariance_shrinkage: float = 0.25,
    cvar_alpha: float = 0.95,
    solver_method: str = "CLARABEL",
) -> dict[str, Any]:
    """Build a schema-valid ``portfolio_policy/1.0`` payload for FPE StrategyBudgetModel."""
    eff_min_cash = max(float(min_cash_weight), round(1.0 - float(max_total_allocation), 6))
    return {
        "schema_version": "portfolio_policy/1.0",
        "decision_level": "STRATEGY_BUDGET",
        "return_column": "net_return",
        "scenario_id": "etf_admission_fpe_bridge_v1",
        "annualization": TRADING_DAYS_PER_YEAR,
        "objective": {
            "risk_aversion": float(risk_aversion),
            "tail_aversion": float(tail_aversion),
            "weight_change_penalty": float(weight_change_penalty),
            "uncertainty_penalty": float(uncertainty_penalty),
            "covariance_shrinkage": float(covariance_shrinkage),
            "cvar_alpha": float(cvar_alpha),
        },
        "constraints": {
            "min_cash": eff_min_cash,
            "max_total_allocation": float(max_total_allocation),
            "default_max_strategy_weight": float(max_strategy_weight),
            "role_min_allocations": {
                "PROTECTION": 0.15,
                "DIVERSIFICATION": 0.10,
            },
            "role_max_allocations": {
                "RETURN": 1.00,
                "PROTECTION": 0.80,
                "DIVERSIFICATION": 0.85,
            },
        },
        "family_selection": {
            "max_combinations": 256,
            "max_versions_per_family": 4,
        },
        "selection_epsilon": 1e-9,
        "solver": {
            "method": solver_method,
            "max_iterations": 1000,
            "tolerance": 1e-10,
        },
    }


def run_fpe_strategy_budget(
    *,
    strategy_returns: pd.DataFrame,
    descriptors: Mapping[str, ETFFPEStrategyDescriptor],
    role_evidence: Mapping[str, Any] | None = None,
    benchmark_returns: pd.Series | None = None,
    asset_returns_for_e5: pd.DataFrame | None = None,
    current_weights: Mapping[str, float] | None = None,
    max_total_allocation: float = 0.95,
    min_cash_weight: float = 0.05,
    max_strategy_weight: float = 0.35,
    enforce_family_exclusivity: bool = False,
    risk_aversion: float = 4.0,
    tail_aversion: float = 0.25,
    uncertainty_penalty: float = 1.645,
    weight_change_penalty: float = 0.00005,
    solver_method: str | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Research only. No release, approval or live allocation is produced.

    Callers must supply independently reviewed FPE RoleEvidence for every strategy.
    Descriptor heuristics are for display only. Formal decisions require the FPE
    orchestrator, its independent audit and the published receipt.

    Simulate a cross-strategy ETF budget using ``factor-portfolio-engine`` StrategyBudgetModel.

    Applies FPE's MacroController (when ``benchmark_returns`` is provided) and
    E5 Absorption Ratio systemic-coupling cap (when ``asset_returns_for_e5`` is provided).
    """
    if not role_evidence:
        raise ValueError("Reviewed role_evidence is required for ETF budget simulations")
    global_max_weight = require_finite_float(max_strategy_weight, "max_strategy_weight")
    if not 0.0 <= global_max_weight <= 1.0:
        raise ValueError(f"max_strategy_weight must be in [0, 1], got {max_strategy_weight!r}")
    from fpe.core.contracts import DecisionLevel, RunContext
    from fpe.core.decision_spi import DecisionInputs
    from fpe.core.policy import compile_policy
    from fpe.live.market_context.macro_controller import (
        MacroControllerConfig,
        evaluate_macro_regime,
    )
    from fpe.paper.model import StrategyBudgetModel
    from fpe.paper.types import (
        RoleEvidence,
        ShortAlphaStrategyInputs,
        StrategyDataset,
        StrategyMetadata,
    )

    cols = [c for c in strategy_returns.columns if c in descriptors]
    if len(cols) < 2:
        raise ValueError(
            "need at least 2 strategies present in both strategy_returns and descriptors"
        )
    as_of_dt = as_of or datetime.now(timezone.utc)
    if pd.isna(as_of_dt):
        raise ValueError("Invalid as_of")
    if as_of_dt.tzinfo is None:
        as_of_dt = as_of_dt.replace(tzinfo=timezone.utc)
    cutoff = pd.Timestamp(as_of_dt).tz_convert("Asia/Shanghai").tz_localize(None)

    def through_cutoff(frame: pd.DataFrame) -> pd.DataFrame:
        dated = frame.set_axis(checked_session_index(frame.index))
        past = dated.loc[dated.index <= cutoff].sort_index()
        if past.index.normalize().has_duplicates:
            raise ValueError("Duplicate return session")
        return past

    clean_rets = through_cutoff(strategy_returns[cols]).dropna(how="any")
    if len(clean_rets) < 30:
        raise ValueError("need at least 30 aligned return sessions for FPE StrategyBudgetModel")
    if benchmark_returns is not None:
        benchmark_returns = through_cutoff(benchmark_returns.to_frame()).iloc[:, 0]
    if asset_returns_for_e5 is not None:
        asset_returns_for_e5 = through_cutoff(asset_returns_for_e5)

    eff_max_total = float(max_total_allocation)
    macro_summary: dict[str, Any] = {}
    if benchmark_returns is not None and len(benchmark_returns.dropna()) >= 70:
        b = benchmark_returns.dropna().astype(float).to_numpy()
        b_closes = np.cumprod(1.0 + b)
        snap = evaluate_macro_regime(
            benchmark_returns=b,
            benchmark_closes=b_closes,
            as_of=as_of_dt,
            config=MacroControllerConfig(
                min_total_allocation=max(0.45, min(0.75, eff_max_total - 0.30)),
                max_total_allocation=eff_max_total,
            ),
        )
        eff_max_total = min(eff_max_total, float(snap.max_total_allocation))
        macro_summary = snap.to_dict()

    e5_mult = 1.0
    e5_z: float | None = None
    if asset_returns_for_e5 is not None and not asset_returns_for_e5.empty:
        e5_mult, e5_z = compute_absorption_regime_multiplier(asset_returns_for_e5)
        eff_max_total = min(eff_max_total, float(max_total_allocation) * e5_mult)

    curr_map = {str(k): float(v) for k, v in (current_weights or {}).items()}
    metadata: dict[str, StrategyMetadata] = {}
    for sid in cols:
        desc = descriptors[sid]
        role = role_evidence.get(sid)
        if (
            not isinstance(role, RoleEvidence)
            or role.strategy_id != sid
            or not isinstance(role.evidence_id, str)
            or not role.evidence_id.strip()
            or not role.is_eligible_standalone
        ):
            raise ValueError(f"Missing or ineligible role_evidence for {sid}")
        if not isinstance(role.limits, Mapping):
            raise ValueError(f"Invalid role_evidence limits for {sid}")
        desc_cap = require_finite_float(desc.max_weight, f"desc.max_weight[{sid}]")
        if not 0.0 <= desc_cap <= 1.0:
            raise ValueError(f"Invalid descriptor max_weight for {sid}: {desc.max_weight!r}")
        reviewed_cap = min(desc_cap, global_max_weight)
        for field in ("max_role_budget", "max_weight"):
            if field in role.limits:
                cap = require_finite_float(
                    role.limits[field], f"role_evidence.limits.{field}[{sid}]"
                )
                if not 0.0 <= cap <= 1.0:
                    raise ValueError(f"Invalid role_evidence {field} for {sid}")
                reviewed_cap = min(reviewed_cap, cap)
        metadata[sid] = StrategyMetadata(
            strategy_id=sid,
            version=desc.version,
            family_id=desc.family_id if enforce_family_exclusivity else None,
            max_weight=reviewed_cap,
            card_sha256=desc.card_sha256,
            current_weight=curr_map.get(sid, 0.0),
            role=role,
        )

    dates = tuple(normalize_trade_date(clean_rets.index).strftime("%Y-%m-%d").tolist())
    dataset = StrategyDataset(
        strategy_ids=tuple(cols),
        dates=dates,
        returns=clean_rets.to_numpy(dtype=float),
        metadata=metadata,
        source_hashes={
            "strategy_returns_sha256": hashlib.sha256(
                clean_rets.to_csv().encode("utf-8")
            ).hexdigest()
        },
        scenario_id="etf_admission_fpe_bridge_v1",
    )

    policy_dict = build_fpe_strategy_budget_policy_dict(
        max_total_allocation=eff_max_total,
        min_cash_weight=min_cash_weight,
        max_strategy_weight=max_strategy_weight,
        risk_aversion=risk_aversion,
        tail_aversion=tail_aversion,
        uncertainty_penalty=uncertainty_penalty,
        weight_change_penalty=weight_change_penalty,
        solver_method=solver_method or _default_fpe_solver(),
    )
    compiled = compile_policy(policy_dict)
    inputs = DecisionInputs(
        values={
            "strategy_returns": ShortAlphaStrategyInputs(
                dataset=dataset, base_profile={"strategies": []}
            )
        },
        input_headers={},
    )
    context = RunContext(
        run_id="etf_fpe_bridge",
        decision_at=as_of_dt,
        known_at_cutoff=as_of_dt,
        decision_level=DecisionLevel.STRATEGY_BUDGET,
        policy_sha256=compiled.sha256,
        seed=42,
        publish_root=Path(tempfile.gettempdir()) / "etf_fpe_bridge_runs",
    )
    model = StrategyBudgetModel()
    solution = model.optimize(context, inputs, compiled)

    allocations = {
        row.strategy_id: float(row.allocation)
        for row in solution.allocations
        if row.allocation > 1e-9
    }
    return {
        "research_only": True,
        "status": solution.status.value,
        "allocations": allocations,
        "cash_weight": float(solution.cash_weight),
        "expected_annual_return": float(solution.expected_annual_return),
        "predicted_annual_volatility": float(solution.predicted_annual_volatility),
        "predicted_daily_cvar": float(solution.predicted_daily_cvar),
        "effective_max_total_allocation": eff_max_total,
        "e5_absorption_zscore": e5_z,
        "e5_coupling_multiplier": e5_mult,
        "macro_regime": macro_summary,
    }


def compute_lookthrough_asset_exposure(
    strategy_budgets: Mapping[str, float],
    strategy_target_weights: Mapping[str, Mapping[str, float]],
    *,
    sleeve_by_code: Mapping[str, str] | None = None,
    max_single_etf_weight: float = 0.30,
    max_sleeve_weights: Mapping[str, float] | None = None,
    nav_premium_by_code: Mapping[str, float] | None = None,
    max_qdii_premium_pct: float = 0.03,
    cross_border_codes: set[str] | None = None,
    defensive_overflow_code: str | None = "511010.SH",
) -> dict[str, Any]:
    """Compute look-through underlying ETF weights with hard caps & QDII premium circuit breaker."""
    raw_etf: dict[str, float] = {}
    for sid, budget in strategy_budgets.items():
        b = float(budget)
        if not math.isfinite(b) or b <= 1e-12:
            continue
        for code, w in strategy_target_weights.get(sid, {}).items():
            wv = float(w)
            if math.isfinite(wv) and wv > 1e-12:
                raw_etf[code] = raw_etf.get(code, 0.0) + b * wv

    blocked_high_premium: dict[str, float] = {}
    filtered: dict[str, float] = {}
    prem_map = nav_premium_by_code or {}
    cb_set = cross_border_codes or set()

    def premium_blocked(code: str) -> bool:
        prem = prem_map.get(code)
        if (
            code in cb_set
            and prem is not None
            and math.isfinite(prem)
            and prem > max_qdii_premium_pct
        ):
            blocked_high_premium[code] = float(prem)
            return True
        return False

    for code, w in raw_etf.items():
        if not premium_blocked(code):
            filtered[code] = w

    capped: dict[str, float] = {
        c: min(w, float(max_single_etf_weight)) for c, w in filtered.items()
    }

    if sleeve_by_code and max_sleeve_weights:
        by_sleeve: dict[str, list[str]] = {}
        for c in capped:
            sl = str(sleeve_by_code.get(c, "other"))
            by_sleeve.setdefault(sl, []).append(c)
        for sl, cap in max_sleeve_weights.items():
            members = by_sleeve.get(sl, [])
            tot = sum(capped[c] for c in members)
            if tot > float(cap) + 1e-12 and tot > 0.0:
                scale = float(cap) / tot
                for c in members:
                    capped[c] *= scale

    gross_invested = sum(capped.values())
    raw_gross = sum(raw_etf.values())
    trimmed_weight = max(0.0, raw_gross - gross_invested)
    if (
        trimmed_weight > 1e-12
        and defensive_overflow_code
        and not premium_blocked(defensive_overflow_code)
    ):
        room = max(0.0, float(max_single_etf_weight) - capped.get(defensive_overflow_code, 0.0))
        sleeve_room = max(0.0, 1.0 - gross_invested)
        if sleeve_by_code and max_sleeve_weights:
            def_sl = str(sleeve_by_code.get(defensive_overflow_code, "other"))
            if def_sl in max_sleeve_weights:
                cur_sl = sum(
                    w for c, w in capped.items() if str(sleeve_by_code.get(c, "other")) == def_sl
                )
                sleeve_room = min(sleeve_room, max(0.0, float(max_sleeve_weights[def_sl]) - cur_sl))
        add = min(trimmed_weight, room, sleeve_room)
        if add > 1e-12:
            capped[defensive_overflow_code] = capped.get(defensive_overflow_code, 0.0) + add
            gross_invested += add

    cash_weight = max(0.0, 1.0 - gross_invested)
    sleeve_summary: dict[str, float] = {}
    if sleeve_by_code:
        for c, w in capped.items():
            sl = str(sleeve_by_code.get(c, "other"))
            sleeve_summary[sl] = sleeve_summary.get(sl, 0.0) + w

    return {
        "etf_weights": {c: round(w, 6) for c, w in sorted(capped.items()) if w > 1e-9},
        "cash_weight": round(cash_weight, 6),
        "gross_invested": round(gross_invested, 6),
        "sleeve_exposure": {k: round(v, 6) for k, v in sorted(sleeve_summary.items())},
        "blocked_high_premium": blocked_high_premium,
        "trimmed_before_overflow": round(trimmed_weight, 6),
    }
