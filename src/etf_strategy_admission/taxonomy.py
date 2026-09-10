"""Strategy-family taxonomy and versioned evaluation contracts.

The taxonomy is an admission-side contract.  It does not calculate signals,
returns, costs, or lifecycle state.  A card's ``family`` describes the main
mechanism; the derived evaluation profile describes which Review evidence is
necessary to judge that mechanism.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EvaluationContract:
    """Immutable evaluation requirements for one strategy card."""

    profile_id: str
    version: str
    family: str
    rationale: str
    primary_metrics: tuple[str, ...]
    required_review_boards: tuple[str, ...]


_CONTRACTS: dict[str, EvaluationContract] = {
    "trend_rotation": EvaluationContract(
        profile_id="trend_rotation",
        version="v1",
        family="momentum/rotation",
        rationale="judge persistent selection alpha after costs, turnover and regime splits",
        primary_metrics=(
            "annual_return",
            "sharpe",
            "max_drawdown",
            "cost_drag",
            "turnover",
            "fill_ratio",
        ),
        required_review_boards=("execution", "exposure", "regime"),
    ),
    "timing_overlay": EvaluationContract(
        profile_id="timing_overlay",
        version="v1",
        family="timing_overlay/rotation_with_gate",
        rationale="judge drawdown protection, exposure response and false gate decisions",
        primary_metrics=(
            "max_drawdown",
            "drawdown_duration",
            "recovery_days",
            "mean_exposure_multiplier",
            "turnover",
            "cost_drag",
        ),
        required_review_boards=("execution", "exposure", "gate", "regime"),
    ),
    "diversifier": EvaluationContract(
        profile_id="diversifier",
        version="v1",
        family="allocation",
        rationale="judge marginal portfolio benefit, co-crash risk and concentration",
        primary_metrics=(
            "combo_delta_sharpe",
            "combo_delta_max_drawdown",
            "same_crash_overlap",
            "pnl_corr",
            "clone_concentration",
            "turnover",
        ),
        required_review_boards=("execution", "exposure", "overlap", "combo_marginal"),
    ),
    "relative_value": EvaluationContract(
        profile_id="relative_value",
        version="v1",
        family="premium_discount/arbitrage",
        rationale="judge signal closure, reference-data integrity, capacity and holding risk",
        primary_metrics=(
            "mean_premium_discount",
            "max_abs_premium_discount",
            "fill_ratio",
            "capacity_status",
            "cost_drag",
            "discount_persistence",
        ),
        required_review_boards=("execution", "exposure", "premium_discount"),
    ),
    "intraday_execution": EvaluationContract(
        profile_id="intraday_execution",
        version="v1",
        family="intraday",
        rationale="judge timestamp fidelity, executable fills, capacity and forward decay",
        primary_metrics=(
            "fill_ratio",
            "slippage",
            "impact",
            "capacity_status",
            "tradable_decay",
        ),
        required_review_boards=("execution", "exposure", "longitudinal"),
    ),
}

_SUPPORTED_FAMILIES = frozenset(
    {
        "momentum",
        "rotation",
        "timing_overlay",
        "allocation",
        "premium_discount",
        "intraday",
        "arbitrage",
    }
)


def classify_card(raw: Mapping[str, Any]) -> EvaluationContract:
    """Return the evaluation contract implied by a Strategy Card.

    Classification uses explicit mechanism fields rather than strategy names.
    A rotation card with a declared Gate is evaluated as a timing overlay,
    because gate-on/gate-off behavior is its admission-critical claim.
    """

    family = str(raw.get("family", "")).strip()
    if family not in _SUPPORTED_FAMILIES:
        raise ValueError(f"unsupported strategy family: {family!r}")
    signal = raw.get("signal_definition", {})
    gate = signal.get("gate") if isinstance(signal, Mapping) else None
    has_gate = isinstance(gate, Mapping) and bool(str(gate.get("gate_id", "")).strip())
    if family in {"premium_discount", "arbitrage"}:
        profile_id = "relative_value"
    elif family == "allocation":
        profile_id = "diversifier"
    elif family == "intraday":
        profile_id = "intraday_execution"
    elif family == "timing_overlay" or has_gate:
        profile_id = "timing_overlay"
    else:
        profile_id = "trend_rotation"
    return _CONTRACTS[profile_id]


def contract_to_row(
    *,
    strategy_id: str,
    strategy_version: str,
    contract: EvaluationContract,
    strategy_family: str | None = None,
) -> dict[str, str]:
    """Serialize a contract into a review artifact row."""

    return {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "family": strategy_family or contract.family,
        "evaluation_family": contract.family,
        "evaluation_profile": contract.profile_id,
        "evaluation_profile_version": contract.version,
        "evaluation_rationale": contract.rationale,
        "primary_metrics": ";".join(contract.primary_metrics),
        "required_review_boards": ";".join(contract.required_review_boards),
        "evidence_status": "declared",
    }


def parse_required_boards(value: Any) -> tuple[str, ...]:
    """Parse the immutable semicolon representation stored in Review rows."""

    if not isinstance(value, str):
        return ()
    return tuple(item for item in (part.strip() for part in value.split(";")) if item)
