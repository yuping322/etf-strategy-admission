"""Fail-closed admission decision rules."""

from __future__ import annotations

import pandas as pd

from ..models import ReviewResult
from ..rules import aggregate_rule_results
from ..taxonomy import parse_required_boards


def decide(
    *,
    strategy_id: str,
    strategy_version: str,
    engineering_status: str,
    single_board: pd.DataFrame,
    lockbox_available: bool = False,
    data_status: str = "PASS",
    equivalence_status: str = "pending",
) -> ReviewResult:
    reasons: list[str] = []
    if engineering_status in {"FAILED", "DATA_BLOCKED"} or data_status == "BLOCK":
        return ReviewResult(
            strategy_id,
            strategy_version,
            "DataBlocked",
            engineering_status,
            ("engineering_or_data_block",),
        )
    if equivalence_status == "rejected":
        return ReviewResult(
            strategy_id,
            strategy_version,
            "DataBlocked",
            engineering_status,
            ("source_equivalence_rejected",),
        )
    if single_board.empty:
        return ReviewResult(
            strategy_id, strategy_version, "DataBlocked", engineering_status, ("review_missing",)
        )
    row = single_board.iloc[0]
    if not lockbox_available:
        reasons.append("lockbox_missing")
    if equivalence_status != "verified":
        reasons.append("source_equivalence_pending")
    if float(row.get("n_observations", 0)) < 2:
        reasons.append("insufficient_observations")
    if float(row.get("max_capital_usage", 0.0)) > 1.000000001:
        reasons.append("capital_usage_exceeded")
    if reasons:
        return ReviewResult(
            strategy_id, strategy_version, "Watch", engineering_status, tuple(reasons)
        )
    return ReviewResult(
        strategy_id, strategy_version, "Promote", engineering_status, ("minimum_gates_passed",)
    )


def build_decision_table(
    *,
    single_strategy_board: pd.DataFrame,
    period_board: pd.DataFrame | None = None,
    execution_board: pd.DataFrame | None = None,
    exposure_board: pd.DataFrame | None = None,
    engineering_board: pd.DataFrame | None = None,
    gate_review_board: pd.DataFrame | None = None,
    trial_census_board: pd.DataFrame | None = None,
    portfolio_review_boards: dict[str, pd.DataFrame] | None = None,
    rule_version: str = "etf_admission_rules_v1",
    require_lockbox: bool = True,
    lockbox_available: bool = False,
    dependency_version: str = "analysis_v2_unverified",
    evaluation_rule_board: pd.DataFrame | None = None,
    recommended_paper_allocations: dict[str, float] | None = None,
) -> pd.DataFrame:
    """Create a fail-closed decision table from review artifacts only.

    This function intentionally accepts no prices or strategy builders.  A
    missing review artifact downgrades a candidate to ``Watch``; a hard data,
    PIT, execution or accounting failure yields ``DataBlocked``.
    """
    if evaluation_rule_board is not None and not evaluation_rule_board.empty:
        return _build_v2_decision_table(
            evaluation_rule_board,
            engineering_board=engineering_board,
            recommended_paper_allocations=recommended_paper_allocations or {},
            dependency_version=dependency_version,
        )
    portfolio_review_boards = portfolio_review_boards or {}
    frames = [
        frame
        for frame in (
            single_strategy_board,
            period_board,
            execution_board,
            exposure_board,
            engineering_board,
            gate_review_board,
            trial_census_board,
            *portfolio_review_boards.values(),
        )
        if frame is not None and not frame.empty
    ]
    ids: set[tuple[str, str]] = set()
    for frame in frames:
        if {"strategy_id", "strategy_version"}.issubset(frame.columns):
            ids.update(
                (str(row.strategy_id), str(row.strategy_version))
                for row in frame[["strategy_id", "strategy_version"]].itertuples()
                if str(row.strategy_id).strip() and str(row.strategy_version).strip()
            )
    rows: list[dict[str, object]] = []
    for strategy_id, strategy_version in sorted(ids):
        row = _first_row(single_strategy_board, strategy_id, strategy_version)
        periods = _strategy_rows(period_board, strategy_id, strategy_version)
        execution = _strategy_rows(execution_board, strategy_id, strategy_version)
        exposure = _strategy_rows(exposure_board, strategy_id, strategy_version)
        engineering = _first_row(engineering_board, strategy_id, strategy_version)
        census = _first_row(trial_census_board, strategy_id, strategy_version)
        reasons: list[str] = []
        hard_blocks: list[str] = []
        engineering_status = str(engineering.get("engineering_status", "UNKNOWN"))
        data_status = str(engineering.get("data_status", "PASS"))
        equivalence_status = str(engineering.get("equivalence_status", "pending"))
        evaluation_profile = str(engineering.get("evaluation_profile", "legacy_default"))
        evaluation_profile_version = str(engineering.get("evaluation_profile_version", ""))
        if engineering_status in {"FAILED", "DATA_BLOCKED", "RISK_BLOCKED"}:
            hard_blocks.append("engineering_failed")
        if data_status == "BLOCK":
            hard_blocks.append("data_blocked")
        if dependency_version in {"analysis_v2_unverified", "analysis_v2_pending_lock"}:
            reasons.append("dependency_unverified")
        if equivalence_status == "rejected":
            hard_blocks.append("source_equivalence_rejected")
        elif equivalence_status != "verified":
            reasons.append("source_equivalence_pending")
        if row.empty or str(row.get("evidence_status", "data_missing")) in {
            "data_missing",
            "blocked",
        }:
            hard_blocks.append("single_strategy_review_missing")
        if not execution.empty:
            fill = pd.to_numeric(execution.get("fill_ratio"), errors="coerce")
            if fill.notna().any() and float(fill.min()) < 0.30:
                reasons.append("capacity_fill_ratio_failed")
            if execution.get("capacity_status", pd.Series(dtype=object)).eq("failed").any():
                reasons.append("capacity_status_failed")
        else:
            reasons.append("execution_review_missing")
        if exposure.empty:
            reasons.append("etf_exposure_review_missing")
        period_labels = set(periods.get("period_label", pd.Series(dtype=object)))
        if require_lockbox and "lockbox" not in period_labels:
            reasons.append("lockbox_review_missing")
        if require_lockbox and not lockbox_available:
            reasons.append("lockbox_approval_missing")
        if "validation" not in period_labels:
            reasons.append("validation_review_missing")
        _append_portfolio_review_reasons(
            reasons,
            portfolio_review_boards,
            strategy_id,
            strategy_version,
        )
        _append_evaluation_contract_reasons(
            reasons,
            hard_blocks,
            engineering,
            {
                "execution": execution,
                "exposure": exposure,
                "gate": _strategy_rows(gate_review_board, strategy_id, strategy_version),
                **{
                    name: _evaluation_board_rows(name, board, strategy_id, strategy_version)
                    for name, board in portfolio_review_boards.items()
                },
            },
        )
        trial_status = str(census.get("trial_census_status", "missing"))
        if trial_status not in {"populated", "complete"}:
            reasons.append("trial_census_incomplete")
        decision = "DataBlocked" if hard_blocks else "Promote"
        if reasons and decision == "Promote":
            decision = "Watch"
        if row.empty:
            decision = "NotEvaluated" if not hard_blocks else "DataBlocked"
        rows.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "engineering_status": engineering_status,
                "data_status": data_status,
                "equivalence_status": equivalence_status,
                "family": engineering.get("family", ""),
                "evaluation_profile": evaluation_profile,
                "evaluation_profile_version": evaluation_profile_version,
                "source_evidence_id": engineering.get("source_evidence_id", ""),
                "admission_decision": decision,
                "recommended_role": row.get("requested_role", "None"),
                "confidence": "low" if reasons or hard_blocks else "medium",
                "hard_block_codes": ";".join(dict.fromkeys(hard_blocks)),
                "positive_evidence_codes": "minimum_review_passed" if not hard_blocks else "",
                "lockbox_result": "ok" if "lockbox" in period_labels else "missing",
                "forward_result": "ok" if "forward" in period_labels else "missing",
                "capacity_status": "failed" if "capacity_fill_ratio_failed" in reasons else "ok",
                "cost_decay": row.get("cost_drag", 0.0),
                "tradable_decay": row.get("fill_ratio", 1.0),
                "defect_tags": ";".join(dict.fromkeys(reasons)),
                "dependency_version": dependency_version,
                "clone_concentration": row.get("clone_concentration", 0.0),
                "combo_delta_sharpe": row.get("combo_delta_sharpe", 0.0),
                "combo_delta_max_drawdown": row.get("combo_delta_max_drawdown", 0.0),
                "same_crash_overlap": row.get("same_crash_overlap", 0.0),
                "overfitting_evidence_status": trial_status,
                "trial_count_total": census.get("trial_count_total", 0),
                "rule_version": rule_version,
                "review_note": ";".join(dict.fromkeys(reasons)),
            }
        )
    return pd.DataFrame(rows)


def _build_v2_decision_table(
    rules: pd.DataFrame,
    *,
    engineering_board: pd.DataFrame | None,
    recommended_paper_allocations: dict[str, float],
    dependency_version: str,
) -> pd.DataFrame:
    """Aggregate the immutable v2 long table without loading any market data."""
    engineering_board = engineering_board if engineering_board is not None else pd.DataFrame()
    rows: list[dict[str, object]] = []
    for (strategy_id, version), group in rules.groupby(
        ["strategy_id", "strategy_version"], dropna=False
    ):
        group = group.copy()
        decision = aggregate_rule_results(group["result"].astype(str).tolist())
        profile = str(group.get("evaluation_profile", pd.Series(["trend_rotation"])).iloc[0])
        engineering = _first_row(engineering_board, str(strategy_id), str(version))
        failed = (
            group.loc[group["result"].isin(["REJECT", "BLOCKED"]), "rule_id"].astype(str).tolist()
        )
        watched = (
            group.loc[group["result"].isin(["WATCH", "INSUFFICIENT"]), "rule_id"]
            .astype(str)
            .tolist()
        )
        counts = group["result"].value_counts().to_dict()
        max_allocation = float(recommended_paper_allocations.get(profile, 0.0))
        rows.append(
            {
                "strategy_id": str(strategy_id),
                "strategy_version": str(version),
                "engineering_status": engineering.get("engineering_status", "PASS"),
                "data_status": engineering.get("data_status", "PASS"),
                "equivalence_status": engineering.get("equivalence_status", "pending"),
                "family": engineering.get("family", profile),
                "evaluation_profile": profile,
                "admission_decision": decision,
                "recommended_stage": "paper" if decision == "Promote" else "none",
                "recommended_max_allocation": max_allocation if decision == "Promote" else 0.0,
                "recommended_role": engineering.get("requested_role", "None"),
                "confidence": "high" if decision == "Promote" else "low",
                "hard_block_codes": ";".join(failed) if decision == "DataBlocked" else "",
                "positive_evidence_codes": ";".join(
                    group.loc[group["result"].eq("PASS"), "rule_id"].astype(str).tolist()
                ),
                "rule_result_counts": ";".join(
                    f"{key}={value}" for key, value in sorted(counts.items())
                ),
                "failed_rule_ids": ";".join(failed),
                "watch_rule_ids": ";".join(watched),
                "dependency_version": dependency_version,
                "rule_version": str(group["rule_version"].iloc[0]),
                "metrics_version": str(group.get("metrics_version", pd.Series([""])).iloc[0]),
                "review_note": ";".join(dict.fromkeys(failed + watched)),
            }
        )
    return pd.DataFrame(rows)


def _append_portfolio_review_reasons(
    reasons: list[str],
    boards: dict[str, pd.DataFrame],
    strategy_id: str,
    strategy_version: str,
) -> None:
    """Expose ETF portfolio evidence gaps as explicit Watch reasons.

    These are soft gates in the v1 rule set: optional NAV/index/regime feeds
    cannot be silently ignored, but they do not become hard blocks until a
    future rule version declares the corresponding dataset mandatory.
    """
    for name, board in boards.items():
        if board is None or board.empty:
            if name in {"longitudinal", "regime", "gate"}:
                reasons.append(f"{name}_review_missing")
            continue
        scoped = _strategy_rows(board, strategy_id, strategy_version)
        if scoped.empty and name in {"longitudinal", "regime", "gate"}:
            reasons.append(f"{name}_review_missing")
            continue
        statuses = (
            scoped.get("evidence_status", pd.Series(dtype=object))
            if not scoped.empty
            else board.get("evidence_status", pd.Series(dtype=object))
        )
        if statuses.astype(str).isin({"data_missing", "blocked"}).any():
            reasons.append(f"{name}_review_missing")
        if statuses.astype(str).eq("insufficient_sample").any():
            reasons.append(f"{name}_sample_insufficient")


def _append_evaluation_contract_reasons(
    reasons: list[str],
    hard_blocks: list[str],
    engineering: pd.Series,
    boards: dict[str, pd.DataFrame],
) -> None:
    """Require the Review evidence appropriate for the strategy mechanism.

    Missing or insufficient evidence keeps a strategy at Watch.  An explicit
    blocked board is a hard block, so a data/PIT failure cannot be covered by
    a favorable return metric.
    """

    required = parse_required_boards(engineering.get("required_review_boards", ""))
    for name in required:
        board = boards.get(name)
        if board is None or board.empty:
            reasons.append(f"evaluation_{name}_missing")
            continue
        statuses = board.get("evidence_status", pd.Series(dtype=object)).astype(str)
        if statuses.isin({"blocked"}).any():
            hard_blocks.append(f"evaluation_{name}_blocked")
        elif statuses.isin({"data_missing", "insufficient_sample"}).any():
            reasons.append(f"evaluation_{name}_incomplete")


def _evaluation_board_rows(
    name: str, board: pd.DataFrame | None, strategy_id: str, strategy_version: str
) -> pd.DataFrame:
    """Scope strategy boards while retaining explicitly portfolio-global evidence."""

    if name in {"overlap", "combo_marginal", "premium_discount", "tracking_error"}:
        return board if board is not None else pd.DataFrame()
    return _strategy_rows(board, strategy_id, strategy_version)


def _strategy_rows(
    frame: pd.DataFrame | None, strategy_id: str, strategy_version: str
) -> pd.DataFrame:
    if (
        frame is None
        or frame.empty
        or not {"strategy_id", "strategy_version"}.issubset(frame.columns)
    ):
        return pd.DataFrame()
    return frame[
        frame["strategy_id"].eq(strategy_id) & frame["strategy_version"].eq(strategy_version)
    ]


def _first_row(frame: pd.DataFrame | None, strategy_id: str, strategy_version: str) -> pd.Series:
    rows = _strategy_rows(frame, strategy_id, strategy_version)
    return rows.iloc[0] if not rows.empty else pd.Series(dtype=object)
