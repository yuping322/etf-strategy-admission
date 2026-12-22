"""Rule comparison, aggregation, and row-level compilation helpers."""

from __future__ import annotations

from typing import Any

import pandas as pd


def compare(
    value: float | int | None,
    promote: float | None,
    reject: float | None,
    *,
    higher_is_better: bool = True,
) -> str:
    if value is None or pd.isna(value):
        return "INSUFFICIENT"
    numeric = float(value)
    if higher_is_better:
        if promote is not None and numeric >= float(promote):
            return "PASS"
        if reject is not None and numeric < float(reject):
            return "REJECT"
    else:
        if promote is not None and numeric <= float(promote):
            return "PASS"
        if reject is not None and numeric > float(reject):
            return "REJECT"
    return "WATCH"


def aggregate_rule_results(results: pd.Series | list[str]) -> str:
    values = {
        str(value).strip()
        for value in results
        if value is not None
        and not pd.isna(value)
        and str(value).strip()
        and str(value).strip().lower() != "nan"
    }
    if not values:
        return "DataBlocked"
    unknown = values - {"PASS", "WATCH", "REJECT", "BLOCKED", "INSUFFICIENT", "NOT_APPLICABLE"}
    if unknown:
        return "DataBlocked"
    if "BLOCKED" in values:
        return "DataBlocked"
    if "REJECT" in values:
        return "Reject"
    if "WATCH" in values or "INSUFFICIENT" in values:
        return "Watch"
    return "Promote"


def _append_compiled(
    rows: list[dict[str, Any]],
    strategy_id: str,
    version: str,
    family: str,
    entries: list[tuple[str, str, Any, Any, Any]],
    *,
    higher: bool = True,
    rule_version: str = "etf_decision_rules/2.0",
) -> None:
    for rule_id, metric, observed, promote, reject in entries:
        result = compare(observed, promote, reject, higher_is_better=higher)
        rows.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": version,
                "evaluation_profile": family,
                "rule_id": rule_id,
                "period_label": "all",
                "source_board": family,
                "metric_name": metric,
                "observed_value": observed,
                "promote_threshold": promote,
                "reject_threshold": reject,
                "comparator": ">=" if higher else "<=",
                "result": result,
                "reason_code": rule_id,
                "evidence_status": "ok"
                if observed is not None and not pd.isna(observed)
                else "insufficient_sample",
                "rule_version": rule_version,
            }
        )


def _identities(*frames: pd.DataFrame) -> list[tuple[str, str]]:
    values: set[tuple[str, str]] = set()
    for frame in frames:
        if (
            frame is not None
            and not frame.empty
            and {"strategy_id", "strategy_version"}.issubset(frame.columns)
        ):
            values.update(
                (str(row.strategy_id), str(row.strategy_version))
                for row in frame[["strategy_id", "strategy_version"]].itertuples()
                if str(row.strategy_id).strip() and str(row.strategy_version).strip()
            )
    return sorted(values)


def _scoped(frame: pd.DataFrame | None, strategy_id: str, version: str) -> pd.DataFrame:
    if (
        frame is None
        or frame.empty
        or not {"strategy_id", "strategy_version"}.issubset(frame.columns)
    ):
        return pd.DataFrame()
    return frame[
        frame["strategy_id"].astype(str).eq(strategy_id)
        & frame["strategy_version"].astype(str).eq(version)
    ]


def _first(frame: pd.DataFrame, strategy_id: str, version: str) -> pd.Series:
    scoped = _scoped(frame, strategy_id, version)
    return scoped.iloc[0] if not scoped.empty else pd.Series(dtype=object)


def _primary_rows(frame: pd.DataFrame, strategy_id: str, version: str) -> pd.DataFrame:
    scoped = _scoped(frame, strategy_id, version)
    if "scenario_role" in scoped:
        primary = scoped[scoped["scenario_role"].astype(str).eq("primary")]
        if not primary.empty:
            return primary
    return scoped


def _first_primary(frame: pd.DataFrame, strategy_id: str, version: str) -> pd.Series:
    primary = _primary_rows(frame, strategy_id, version)
    return primary.iloc[0] if not primary.empty else pd.Series(dtype=object)


def _value(frame: pd.DataFrame, column: str) -> Any:
    if frame.empty or column not in frame:
        return None
    value = pd.to_numeric(frame[column], errors="coerce").dropna()
    return float(value.iloc[0]) if not value.empty else None


def _value_at_weight(frame: pd.DataFrame, column: str, weight: float) -> Any:
    """Read a marginal metric at one fixed candidate allocation (fail-closed minimum)."""
    if frame.empty or column not in frame or "candidate_weight" not in frame:
        return None
    scoped = frame[
        pd.to_numeric(frame["candidate_weight"], errors="coerce").sub(weight).abs().lt(1e-9)
    ]
    return _minimum_value(scoped, column)


def _minimum_value(frame: pd.DataFrame, column: str) -> float | None:
    if frame.empty or column not in frame:
        return None
    values = pd.to_numeric(frame[column], errors="coerce").dropna()
    return float(values.min()) if not values.empty else None


def _maximum_value(frame: pd.DataFrame, column: str) -> float | None:
    if frame.empty or column not in frame:
        return None
    values = pd.to_numeric(frame[column], errors="coerce").dropna()
    return float(values.max()) if not values.empty else None


def _append_diversifier_pair_rule(
    rows: list[dict[str, Any]],
    strategy_id: str,
    version: str,
    board: pd.DataFrame,
    rule_version: str,
) -> None:
    """Require that 5% and 10% marginal Sharpe are not both negative."""
    low = _value_at_weight(board, "delta_sharpe", 0.05)
    primary = _value_at_weight(board, "delta_sharpe", 0.10)
    if low is None or primary is None:
        result = "INSUFFICIENT"
        observed: Any = None
        evidence = "insufficient_sample"
    else:
        both_non_negative = low >= 0.0 or primary >= 0.0
        result = "PASS" if both_non_negative else "WATCH"
        observed = {"weight_5": low, "weight_10": primary}
        evidence = "ok"
    rows.append(
        {
            "strategy_id": strategy_id,
            "strategy_version": version,
            "evaluation_profile": "diversifier",
            "rule_id": "combo_5_10_not_both_negative",
            "period_label": "all",
            "source_board": "combo_marginal",
            "metric_name": "delta_sharpe_5_10",
            "observed_value": observed,
            "promote_threshold": "either>=0",
            "reject_threshold": None,
            "comparator": "pair",
            "result": result,
            "reason_code": "combo_5_10_not_both_negative",
            "evidence_status": evidence,
            "rule_version": rule_version,
        }
    )


def _period_metric(
    frame: pd.DataFrame, strategy_id: str, version: str, label: str, metric: str
) -> Any:
    if frame.empty or "period_label" not in frame or metric not in frame:
        return None
    scoped = _scoped(frame, strategy_id, version)
    scoped = scoped[scoped["period_label"].astype(str).eq(label)] if not scoped.empty else scoped
    return _minimum_value(scoped, metric)


def _family_name(engineering: pd.Series) -> str:
    raw = engineering.get("evaluation_profile")
    if raw is None or pd.isna(raw) or not str(raw).strip() or str(raw).strip().lower() == "nan":
        raw = engineering.get("family")
    if raw is None or pd.isna(raw) or not str(raw).strip() or str(raw).strip().lower() == "nan":
        return "unknown"
    family = str(raw).strip()
    aliases = {
        "rotation": "trend_rotation",
        "overlay": "timing_overlay",
        "relative-value": "relative_value",
        "intraday": "intraday_execution",
    }
    return aliases.get(family, family)


def _family_name_from_frame(eng_rows: pd.DataFrame) -> str:
    if eng_rows.empty:
        return "unknown"
    families = {_family_name(row) for _, row in eng_rows.iterrows()}
    if len(families) != 1:
        return "unknown"
    return next(iter(families))
