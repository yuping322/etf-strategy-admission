"""Fail-closed admission decision rules."""

from __future__ import annotations

import pandas as pd

from ..models import ReviewResult
from ..rules import aggregate_rule_results
from ..taxonomy import parse_required_boards

_KNOWN_V2_PROFILES = frozenset(
    {
        "trend_rotation",
        "timing_overlay",
        "diversifier",
        "relative_value",
        "intraday_execution",
    }
)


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
    if engineering_status in {"FAILED", "DATA_BLOCKED", "RISK_BLOCKED"} or data_status in {
        "BLOCK",
        "DATA_BLOCKED",
        "FAILED",
    }:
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
    if "evidence_status" in single_board.columns:
        ev = single_board["evidence_status"].fillna("data_missing").astype(str)
        if ev.isin({"blocked", "data_missing"}).any():
            return ReviewResult(
                strategy_id,
                strategy_version,
                "DataBlocked",
                engineering_status,
                ("review_missing",),
            )
    if not lockbox_available:
        reasons.append("lockbox_missing")
    if equivalence_status != "verified":
        reasons.append("source_equivalence_pending")
    if "n_observations" in single_board.columns:
        obs = pd.to_numeric(single_board["n_observations"], errors="coerce")
        if obs.isna().any() or (obs < 2).any():
            reasons.append("insufficient_observations")
    else:
        reasons.append("insufficient_observations")
    if "max_capital_usage" in single_board.columns:
        cap = pd.to_numeric(single_board["max_capital_usage"], errors="coerce")
        if cap.isna().any() or (cap > 1.000000001).any():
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
    if evaluation_rule_board is not None:
        if not evaluation_rule_board.empty:
            return _build_v2_decision_table(
                evaluation_rule_board,
                engineering_board=engineering_board,
                recommended_paper_allocations=recommended_paper_allocations or {},
                dependency_version=dependency_version,
            )
        return _build_empty_v2_blocked_table(
            single_strategy_board=single_strategy_board,
            engineering_board=engineering_board,
            dependency_version=dependency_version,
            rule_version=rule_version,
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
        single_rows = _strategy_rows(single_strategy_board, strategy_id, strategy_version)
        row = single_rows.iloc[0] if not single_rows.empty else pd.Series(dtype=object)
        periods = _strategy_rows(period_board, strategy_id, strategy_version)
        execution = _strategy_rows(execution_board, strategy_id, strategy_version)
        exposure = _strategy_rows(exposure_board, strategy_id, strategy_version)
        eng_rows = _strategy_rows(engineering_board, strategy_id, strategy_version)
        engineering = eng_rows.iloc[0] if not eng_rows.empty else pd.Series(dtype=object)
        census_rows = _strategy_rows(trial_census_board, strategy_id, strategy_version)
        census = census_rows.iloc[0] if not census_rows.empty else pd.Series(dtype=object)
        reasons: list[str] = []
        hard_blocks: list[str] = []

        if not eng_rows.empty:
            eng_statuses = (
                eng_rows["engineering_status"].fillna("UNKNOWN").astype(str)
                if "engineering_status" in eng_rows.columns
                else pd.Series(["UNKNOWN"], index=eng_rows.index)
            )
            data_statuses = (
                eng_rows["data_status"].fillna("PASS").astype(str)
                if "data_status" in eng_rows.columns
                else pd.Series(["PASS"], index=eng_rows.index)
            )
            eq_statuses = (
                eng_rows["equivalence_status"].fillna("pending").astype(str)
                if "equivalence_status" in eng_rows.columns
                else pd.Series(["pending"], index=eng_rows.index)
            )
        else:
            eng_statuses = pd.Series(["UNKNOWN"])
            data_statuses = pd.Series(["PASS"])
            eq_statuses = pd.Series(["pending"])

        engineering_status = (
            next(
                (s for s in eng_statuses if s in {"FAILED", "DATA_BLOCKED", "RISK_BLOCKED"}),
                str(eng_statuses.iloc[0]),
            )
            if not eng_statuses.empty
            else "UNKNOWN"
        )
        data_status = (
            next(
                (
                    s
                    for s in data_statuses
                    if s in {"BLOCK", "DATA_BLOCKED", "FAILED", "REJECTED", "REJECT"}
                ),
                str(data_statuses.iloc[0]),
            )
            if not data_statuses.empty
            else "PASS"
        )
        equivalence_status = (
            "rejected"
            if eq_statuses.eq("rejected").any()
            else (
                "verified"
                if (not eq_statuses.empty and eq_statuses.eq("verified").all())
                else str(eq_statuses.iloc[0])
            )
        )
        evaluation_profile = str(engineering.get("evaluation_profile", "legacy_default"))
        evaluation_profile_version = str(engineering.get("evaluation_profile_version", ""))

        if eng_statuses.isin({"FAILED", "DATA_BLOCKED", "RISK_BLOCKED"}).any():
            hard_blocks.append("engineering_failed")
        if data_statuses.isin({"BLOCK", "DATA_BLOCKED", "FAILED", "REJECTED", "REJECT"}).any():
            hard_blocks.append("data_blocked")
        if dependency_version in {"analysis_v2_unverified", "analysis_v2_pending_lock"}:
            reasons.append("dependency_unverified")
        if eq_statuses.eq("rejected").any():
            hard_blocks.append("source_equivalence_rejected")
        elif eq_statuses.empty or not eq_statuses.eq("verified").all():
            reasons.append("source_equivalence_pending")

        if single_rows.empty:
            hard_blocks.append("single_strategy_review_missing")
        else:
            single_ev = (
                single_rows["evidence_status"].fillna("data_missing").astype(str)
                if "evidence_status" in single_rows.columns
                else pd.Series(["data_missing"], index=single_rows.index)
            )
            if single_ev.isin({"data_missing", "blocked"}).any():
                hard_blocks.append("single_strategy_review_missing")

        if not execution.empty:
            fill = pd.to_numeric(execution.get("fill_ratio"), errors="coerce")
            if fill.notna().any() and float(fill.min()) < 0.30:
                reasons.append("capacity_fill_ratio_failed")
            if "capacity_status" in execution.columns:
                cap_statuses = execution["capacity_status"].fillna("data_missing").astype(str)
                if cap_statuses.eq("failed").any():
                    reasons.append("capacity_status_failed")
                if cap_statuses.isin({"data_missing", "blocked", ""}).any():
                    reasons.append("capacity_data_missing")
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
        if census_rows.empty:
            trial_status = "missing"
            reasons.append("trial_census_incomplete")
        else:
            census_statuses = (
                census_rows["trial_census_status"].fillna("missing").astype(str)
                if "trial_census_status" in census_rows.columns
                else pd.Series(["missing"], index=census_rows.index)
            )
            if not census_statuses.isin({"populated", "complete"}).all():
                trial_status = next(
                    (s for s in census_statuses if s not in {"populated", "complete"}),
                    "missing",
                )
                reasons.append("trial_census_incomplete")
            else:
                trial_status = str(census_statuses.iloc[0])

        decision = "DataBlocked" if hard_blocks else "Promote"
        if reasons and decision == "Promote":
            decision = "Watch"
        if single_rows.empty:
            decision = "NotEvaluated" if not hard_blocks else "DataBlocked"
        capacity_status = (
            "failed"
            if ("capacity_fill_ratio_failed" in reasons or "capacity_status_failed" in reasons)
            else (
                "data_missing"
                if ("capacity_data_missing" in reasons or "execution_review_missing" in reasons)
                else "ok"
            )
        )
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
                "capacity_status": capacity_status,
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


def _build_empty_v2_blocked_table(
    *,
    single_strategy_board: pd.DataFrame,
    engineering_board: pd.DataFrame | None,
    dependency_version: str,
    rule_version: str,
) -> pd.DataFrame:
    """Fail closed to DataBlocked when an explicitly supplied v2 rule board is empty."""
    ids: set[tuple[str, str]] = set()
    for frame in (single_strategy_board, engineering_board):
        if (
            frame is not None
            and not frame.empty
            and {"strategy_id", "strategy_version"}.issubset(frame.columns)
        ):
            ids.update(
                (str(r.strategy_id), str(r.strategy_version))
                for r in frame[["strategy_id", "strategy_version"]].itertuples()
                if str(r.strategy_id).strip() and str(r.strategy_version).strip()
            )
    rows: list[dict[str, object]] = []
    for strategy_id, version in sorted(ids):
        engineering = _first_row(engineering_board, strategy_id, version)
        rows.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": version,
                "engineering_status": engineering.get("engineering_status", "UNKNOWN"),
                "data_status": engineering.get("data_status", "UNKNOWN"),
                "equivalence_status": engineering.get("equivalence_status", "pending"),
                "family": engineering.get("family", "unknown"),
                "evaluation_profile": engineering.get("evaluation_profile", "unknown"),
                "admission_decision": "DataBlocked",
                "recommended_stage": "none",
                "recommended_max_allocation": 0.0,
                "recommended_role": engineering.get("requested_role", "None"),
                "confidence": "low",
                "hard_block_codes": "empty_evaluation_rule_board",
                "positive_evidence_codes": "",
                "rule_result_counts": "",
                "failed_rule_ids": "empty_evaluation_rule_board",
                "watch_rule_ids": "",
                "dependency_version": dependency_version,
                "rule_version": rule_version,
                "metrics_version": "",
                "review_note": "empty_evaluation_rule_board",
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
        profiles = (
            group["evaluation_profile"].dropna().astype(str).str.strip()
            if "evaluation_profile" in group.columns
            else pd.Series(dtype=str)
        )
        profiles = profiles[profiles.ne("") & profiles.str.lower().ne("nan")]
        profile = str(profiles.iloc[0]) if not profiles.empty else "unknown"
        if (
            profiles.empty
            or profiles.nunique() > 1
            or not set(profiles).issubset(_KNOWN_V2_PROFILES)
        ):
            decision = "DataBlocked"
        engineering = _first_row(engineering_board, str(strategy_id), str(version))
        failed = (
            group.loc[group["result"].isin(["REJECT", "BLOCKED"]), "rule_id"].astype(str).tolist()
        )
        if decision == "DataBlocked" and not failed:
            failed = ["unknown_evaluation_profile"]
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
