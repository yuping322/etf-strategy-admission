"""Versioned ETF admission rules and the review-only rule compiler.

The rule layer is intentionally data-only.  It consumes Review boards and
emits a long table; it never sees prices, providers or strategy callables.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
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


def compile_evaluation_rule_board(
    *,
    single_board: pd.DataFrame,
    period_board: pd.DataFrame | None,
    execution_board: pd.DataFrame | None,
    engineering_board: pd.DataFrame | None,
    exposure_board: pd.DataFrame | None = None,
    product_quality_board: pd.DataFrame | None = None,
    trial_census_board: pd.DataFrame | None = None,
    intent_risk_board: pd.DataFrame | None = None,
    family_boards: dict[str, pd.DataFrame] | None = None,
    rules: RuleSet | None = None,
) -> pd.DataFrame:
    """Compile common and family rules into the only input Decision reads."""
    rules = rules or load_rules()
    period_board = period_board if period_board is not None else pd.DataFrame()
    execution_board = execution_board if execution_board is not None else pd.DataFrame()
    exposure_board = exposure_board if exposure_board is not None else pd.DataFrame()
    engineering_board = engineering_board if engineering_board is not None else pd.DataFrame()
    product_quality_board = (
        product_quality_board if product_quality_board is not None else pd.DataFrame()
    )
    trial_census_board = trial_census_board if trial_census_board is not None else pd.DataFrame()
    intent_risk_board = intent_risk_board if intent_risk_board is not None else pd.DataFrame()
    family_boards = family_boards or {}
    identities = _identities(single_board, engineering_board, execution_board)
    rows: list[dict[str, Any]] = []
    for strategy_id, version in identities:
        primary_rows = _primary_rows(single_board, strategy_id, version)
        single = primary_rows.iloc[0] if not primary_rows.empty else pd.Series(dtype=object)
        eng_rows = _scoped(engineering_board, strategy_id, version)
        engineering = eng_rows.iloc[0] if not eng_rows.empty else pd.Series(dtype=object)
        exec_rows = _scoped(execution_board, strategy_id, version)
        family = _family_name_from_frame(eng_rows)
        profile = rules.evaluation_profiles.get(family, {})

        def add(
            rule_id: str,
            metric: str,
            observed: Any,
            promote: Any,
            reject: Any,
            *,
            higher: bool = True,
            result: str | None = None,
            reason: str = "",
        ) -> None:
            final = result or compare(observed, promote, reject, higher_is_better=higher)
            rows.append(
                {
                    "strategy_id": strategy_id,
                    "strategy_version": version,
                    "evaluation_profile": family,
                    "rule_id": rule_id,
                    "period_label": "all",
                    "source_board": "single_strategy_board",
                    "metric_name": metric,
                    "observed_value": observed,
                    "promote_threshold": promote,
                    "reject_threshold": reject,
                    "comparator": ">=" if higher else "<=",
                    "result": final,
                    "reason_code": reason or rule_id,
                    "evidence_status": str(single.get("evidence_status", "data_missing")),
                    "rule_version": rules.rule_set_id,
                }
            )

        eng_statuses = (
            eng_rows["engineering_status"].fillna("UNKNOWN").astype(str).str.upper()
            if not eng_rows.empty and "engineering_status" in eng_rows.columns
            else pd.Series(["UNKNOWN"])
        )
        data_statuses = (
            eng_rows["data_status"].fillna("UNKNOWN").astype(str).str.upper()
            if not eng_rows.empty and "data_status" in eng_rows.columns
            else pd.Series(["UNKNOWN"])
        )
        eq_statuses = (
            eng_rows["equivalence_status"].fillna("pending").astype(str).str.lower()
            if not eng_rows.empty and "equivalence_status" in eng_rows.columns
            else pd.Series(["pending"])
        )

        eng_pass = not eng_statuses.empty and eng_statuses.isin({"PASS", "OK"}).all()
        eng_blocked = eng_statuses.isin({"FAILED", "DATA_BLOCKED", "RISK_BLOCKED"}).any()
        add(
            "engineering_contract",
            "engineering_status",
            1 if eng_pass else 0,
            1,
            1,
            result="BLOCKED" if eng_blocked else ("PASS" if eng_pass else "WATCH"),
            reason="engineering_contract",
        )
        data_pass = not data_statuses.empty and data_statuses.eq("PASS").all()
        data_blocked = data_statuses.isin(
            {"BLOCK", "DATA_BLOCKED", "REJECTED", "REJECT", "FAILED"}
        ).any()
        add(
            "data_governance",
            "data_status",
            1 if data_pass else 0,
            1,
            1,
            result="BLOCKED" if data_blocked else ("PASS" if data_pass else "WATCH"),
            reason="data_governance",
        )
        eq_pass = not eq_statuses.empty and eq_statuses.eq("verified").all()
        eq_blocked = eq_statuses.eq("rejected").any()
        add(
            "source_equivalence",
            "equivalence_status",
            1 if eq_pass else 0,
            1,
            0,
            result="BLOCKED" if eq_blocked else ("PASS" if eq_pass else "WATCH"),
            reason="source_equivalence",
        )
        required_boards_list: list[str] = []
        if not eng_rows.empty and "required_review_boards" in eng_rows.columns:
            for raw_req in eng_rows["required_review_boards"].dropna():
                for item in str(raw_req).split(";"):
                    if item.strip() and item.strip() not in required_boards_list:
                        required_boards_list.append(item.strip())
        required_boards = tuple(required_boards_list)
        board_map: dict[str, pd.DataFrame] = {
            "execution": execution_board,
            "period": period_board,
            "regime": family_boards.get("regime", pd.DataFrame()),
            "gate": family_boards.get("gate_counterfactual", pd.DataFrame()),
            "overlap": family_boards.get("overlap", pd.DataFrame()),
            "combo_marginal": family_boards.get("combo_marginal", pd.DataFrame()),
            "premium_discount": family_boards.get("premium_discount", pd.DataFrame()),
            "tracking_error": family_boards.get("tracking_error", pd.DataFrame()),
            "longitudinal": family_boards.get("longitudinal", pd.DataFrame()),
            "exposure": exposure_board,
        }
        for board_name in required_boards:
            board = board_map.get(board_name, pd.DataFrame())
            scoped_board = (
                _scoped(board, strategy_id, version)
                if {"strategy_id", "strategy_version"}.issubset(board.columns)
                else board
            )
            statuses = (
                scoped_board["evidence_status"].fillna("data_missing").astype(str)
                if not scoped_board.empty and "evidence_status" in scoped_board.columns
                else pd.Series(dtype=object)
            )
            board_result = (
                "BLOCKED"
                if statuses.eq("blocked").any()
                else "WATCH"
                if scoped_board.empty
                or statuses.empty
                or statuses.isin({"data_missing", "insufficient_sample"}).any()
                else "PASS"
            )
            rows.append(
                {
                    "strategy_id": strategy_id,
                    "strategy_version": version,
                    "evaluation_profile": family,
                    "rule_id": f"required_board:{board_name}",
                    "period_label": "all",
                    "source_board": board_name,
                    "metric_name": "evidence_status",
                    "observed_value": ";".join(statuses.tolist()),
                    "promote_threshold": "ok",
                    "reject_threshold": None,
                    "comparator": "==",
                    "result": board_result,
                    "reason_code": f"required_review_board:{board_name}",
                    "evidence_status": "ok" if board_result == "PASS" else "data_missing",
                    "rule_version": rules.rule_set_id,
                }
            )

        gates = rules.common_paper_gates
        add(
            "validation_sessions",
            "n_observations",
            _period_metric(period_board, strategy_id, version, "validation", "n_observations"),
            gates["validation_min_sessions"],
            gates["validation_min_sessions"],
            reason="validation_sample",
        )
        add(
            "lockbox_sessions",
            "n_observations",
            _period_metric(period_board, strategy_id, version, "lockbox", "n_observations"),
            gates["lockbox_min_sessions"],
            gates["lockbox_min_sessions"],
            reason="lockbox_sample",
        )
        fill = _minimum_value(exec_rows, "notional_fill_ratio")
        if fill is None:
            fill = _minimum_value(exec_rows, "fill_ratio")
        add(
            "notional_fill_ratio",
            "notional_fill_ratio",
            fill,
            gates["fill_ratio_promote"],
            gates["fill_ratio_watch"],
            reason="notional_fill_ratio",
        )
        add(
            "target_drift_p95",
            "target_drift_p95",
            _maximum_value(primary_rows, "target_drift_p95"),
            gates["drift_p95_promote"],
            gates["drift_p95_reject"],
            higher=False,
            reason="target_drift_p95",
        )
        add(
            "max_drawdown",
            "max_drawdown",
            _minimum_value(primary_rows, "max_drawdown"),
            gates["max_drawdown_promote"],
            gates["max_drawdown_reject"],
            reason="max_drawdown",
        )
        _compile_family_rows(
            rows,
            family,
            strategy_id,
            version,
            period_board,
            single,
            profile,
            family_boards,
            rules,
            scenario_board=single_board,
        )
        _compile_product_rows(rows, strategy_id, version, family, product_quality_board, rules)
        if family == "diversifier":
            base_statuses = (
                eng_rows["base_portfolio_status"].fillna("BLOCKED").astype(str)
                if not eng_rows.empty and "base_portfolio_status" in eng_rows.columns
                else pd.Series(["BLOCKED"])
            )
            base_pass = not base_statuses.empty and base_statuses.eq("PASS").all()
            base_status = (
                "PASS" if base_pass else next((s for s in base_statuses if s != "PASS"), "BLOCKED")
            )
            rows.append(
                {
                    "strategy_id": strategy_id,
                    "strategy_version": version,
                    "evaluation_profile": family,
                    "rule_id": "diversifier_base_portfolio",
                    "period_label": "all",
                    "source_board": "evaluation_freeze_record",
                    "metric_name": "base_portfolio_status",
                    "observed_value": base_status,
                    "promote_threshold": "PASS",
                    "reject_threshold": None,
                    "comparator": "==",
                    "result": "PASS" if base_pass else "BLOCKED",
                    "reason_code": str(
                        engineering.get(
                            "base_portfolio_reason", "DIVERSIFIER_BASE_PORTFOLIO_REQUIRED"
                        )
                    ),
                    "evidence_status": "ok" if base_pass else "blocked",
                    "rule_version": rules.rule_set_id,
                }
            )
        census_rows = _scoped(trial_census_board, strategy_id, version)
        if census_rows.empty or "trial_census_status" not in census_rows.columns:
            census_status = "missing"
            census_pass = False
            census_evidence = "data_missing"
        else:
            census_statuses = census_rows["trial_census_status"].fillna("missing").astype(str)
            census_pass = census_statuses.isin({"populated", "complete"}).all()
            census_status = (
                str(census_statuses.iloc[0])
                if census_pass
                else next(
                    (s for s in census_statuses if s not in {"populated", "complete"}),
                    "missing",
                )
            )
            census_evidence = (
                "ok"
                if census_pass
                else str(census_rows.get("evidence_status", pd.Series(["data_missing"])).iloc[0])
            )
        rows.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": version,
                "evaluation_profile": family,
                "rule_id": "trial_census",
                "period_label": "all",
                "source_board": "trial_census_board",
                "metric_name": "trial_census_status",
                "observed_value": census_status,
                "promote_threshold": "complete",
                "reject_threshold": None,
                "comparator": "==",
                "result": "PASS" if census_pass else "WATCH",
                "reason_code": "trial_census",
                "evidence_status": census_evidence,
                "rule_version": rules.rule_set_id,
            }
        )
        risk_rows = _scoped(intent_risk_board, strategy_id, version)
        if risk_rows.empty or "result" not in risk_rows.columns:
            risk_result = "INSUFFICIENT"
            compiled_risk_result = "INSUFFICIENT"
            risk_reason = "intent_risk_budget"
            risk_evidence = "data_missing"
        else:
            risk_vals = risk_rows["result"].fillna("INSUFFICIENT").astype(str).str.upper()
            if risk_vals.eq("RISK_BLOCKED").any():
                risk_result = "RISK_BLOCKED"
                compiled_risk_result = "BLOCKED"
            elif risk_vals.eq("PASS").all():
                risk_result = "PASS"
                compiled_risk_result = "PASS"
            else:
                risk_result = "INSUFFICIENT"
                compiled_risk_result = "INSUFFICIENT"
            failed_ids = [
                str(v)
                for v in risk_rows.get("failed_rule_ids", pd.Series(dtype=object)).dropna()
                if str(v).strip()
            ]
            risk_reason = ";".join(dict.fromkeys(failed_ids)) or "intent_risk_budget"
            risk_evidence = str(
                risk_rows.get("evidence_status", pd.Series(["data_missing"])).iloc[0]
            )
        rows.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": version,
                "evaluation_profile": family,
                "rule_id": "intent_risk_budget",
                "period_label": "all",
                "source_board": "intent_risk_board",
                "metric_name": "result",
                "observed_value": risk_result,
                "promote_threshold": "PASS",
                "reject_threshold": None,
                "comparator": "==",
                "result": compiled_risk_result,
                "reason_code": risk_reason,
                "evidence_status": risk_evidence,
                "rule_version": rules.rule_set_id,
            }
        )
    result = pd.DataFrame(rows)
    if not result.empty:
        result["metrics_version"] = rules.metrics_version
    return result


def _compile_family_rows(
    rows: list[dict[str, Any]],
    family: str,
    strategy_id: str,
    version: str,
    periods: pd.DataFrame,
    single: pd.Series,
    profile: dict[str, Any],
    family_boards: dict[str, pd.DataFrame],
    rules: RuleSet,
    scenario_board: pd.DataFrame | None = None,
) -> None:
    if family == "trend_rotation":
        add_rows = [
            (
                "validation_excess",
                "annual_excess",
                _period_metric(periods, strategy_id, version, "validation", "annual_excess_return"),
                profile.get("validation_excess_promote"),
                profile.get("validation_excess_reject"),
            ),
            (
                "lockbox_excess",
                "annual_excess",
                _period_metric(periods, strategy_id, version, "lockbox", "annual_excess_return"),
                profile.get("lockbox_excess_promote"),
                profile.get("lockbox_excess_reject"),
            ),
            (
                "lockbox_sharpe",
                "sharpe",
                _period_metric(periods, strategy_id, version, "lockbox", "sharpe"),
                profile.get("lockbox_sharpe_promote"),
                profile.get("lockbox_sharpe_reject"),
            ),
        ]
        _append_compiled(
            rows, strategy_id, version, family, add_rows, rule_version=rules.rule_set_id
        )
        stress = _scoped(scenario_board, strategy_id, version)
        if "scenario_role" in stress:
            stress = stress[stress["scenario_role"].astype(str).eq("stress")]
        _append_compiled(
            rows,
            strategy_id,
            version,
            family,
            [
                (
                    "stress_return",
                    "annual_return",
                    _minimum_value(stress, "annual_return"),
                    profile.get("stress_return_promote"),
                    profile.get("stress_return_reject"),
                )
            ],
            rule_version=rules.rule_set_id,
        )
    elif family == "timing_overlay":
        board = _scoped(family_boards.get("gate_counterfactual"), strategy_id, version)
        for rule, metric, promote, reject, higher in (
            (
                "gate_delta_sharpe",
                "delta_sharpe",
                profile.get("delta_sharpe_promote"),
                profile.get("delta_sharpe_reject"),
                True,
            ),
            (
                "gate_return_sacrifice",
                "annual_return_sacrifice",
                profile.get("return_sacrifice_promote"),
                profile.get("return_sacrifice_reject"),
                False,
            ),
        ):
            val = _minimum_value(board, metric) if higher else _maximum_value(board, metric)
            _append_compiled(
                rows,
                strategy_id,
                version,
                family,
                [(rule, metric, val, promote, reject)],
                higher=higher,
                rule_version=rules.rule_set_id,
            )
        _append_compiled(
            rows,
            strategy_id,
            version,
            family,
            [
                (
                    "gate_drawdown_not_worse",
                    "delta_max_drawdown",
                    _minimum_value(board, "delta_max_drawdown"),
                    0.0,
                    None,
                ),
                (
                    "risk_off_days",
                    "risk_off_days",
                    _minimum_value(board, "risk_off_days"),
                    profile.get("risk_off_days"),
                    None,
                ),
                (
                    "risk_off_episodes",
                    "risk_off_episodes",
                    _minimum_value(board, "risk_off_episodes"),
                    profile.get("risk_off_episodes"),
                    None,
                ),
            ],
            higher=True,
            rule_version=rules.rule_set_id,
        )
        _append_compiled(
            rows,
            strategy_id,
            version,
            family,
            [
                (
                    "risk_off_exposure_multiplier",
                    "risk_off_mean_exposure_multiplier",
                    _maximum_value(board, "risk_off_mean_exposure_multiplier"),
                    profile.get("risk_off_multiplier"),
                    None,
                ),
                (
                    "gate_switches_per_year",
                    "switches_per_year",
                    _maximum_value(board, "switches_per_year"),
                    profile.get("switches_per_year_promote"),
                    profile.get("switches_per_year_reject"),
                ),
            ],
            higher=False,
            rule_version=rules.rule_set_id,
        )
    elif family == "diversifier":
        board = _scoped(family_boards.get("combo_marginal"), strategy_id, version)
        for rule, metric, promote, reject, higher in (
            (
                "combo_delta_sharpe",
                "delta_sharpe",
                profile.get("delta_sharpe_promote"),
                profile.get("delta_sharpe_reject"),
                True,
            ),
            (
                "combo_delta_drawdown",
                "delta_max_drawdown",
                profile.get("delta_drawdown_promote"),
                profile.get("delta_drawdown_reject"),
                True,
            ),
            (
                "same_crash_overlap",
                "same_crash_day_ratio",
                profile.get("same_crash_promote"),
                profile.get("same_crash_reject"),
                False,
            ),
            (
                "tracking_index_overlap",
                "tracking_index_overlap",
                profile.get("index_overlap_promote"),
                profile.get("index_overlap_reject"),
                False,
            ),
        ):
            _append_compiled(
                rows,
                strategy_id,
                version,
                family,
                [
                    (
                        rule,
                        metric,
                        _value_at_weight(board, metric, 0.10)
                        if family == "diversifier"
                        and rule in {"combo_delta_sharpe", "combo_delta_drawdown"}
                        else (
                            _minimum_value(board, metric)
                            if higher
                            else _maximum_value(board, metric)
                        ),
                        promote,
                        reject,
                    )
                ],
                higher=higher,
                rule_version=rules.rule_set_id,
            )
        _append_diversifier_pair_rule(rows, strategy_id, version, board, rules.rule_set_id)
    elif family == "relative_value":
        board = _scoped(family_boards.get("relative_value_episode"), strategy_id, version)
        for rule, metric, promote, reject, higher in (
            ("episode_count", "episode_count", profile.get("episodes_promote"), None, True),
            (
                "closure_d5",
                "closure_rate_d5",
                profile.get("closure_d5_promote"),
                profile.get("closure_d5_reject"),
                True,
            ),
            (
                "closure_time",
                "median_closure_days",
                profile.get("closure_days_promote"),
                profile.get("closure_days_reject"),
                False,
            ),
            (
                "episode_adverse",
                "adverse_excursion_p95",
                profile.get("adverse_promote"),
                profile.get("adverse_reject"),
                True,
            ),
            ("episode_net_return", "mean_net_episode_return", 0.0, None, True),
        ):
            val = _minimum_value(board, metric) if higher else _maximum_value(board, metric)
            _append_compiled(
                rows,
                strategy_id,
                version,
                family,
                [(rule, metric, val, promote, reject)],
                higher=higher,
                rule_version=rules.rule_set_id,
            )
    elif family == "intraday_execution":
        board = _scoped(family_boards.get("intraday"), strategy_id, version)
        _append_compiled(
            rows,
            strategy_id,
            version,
            family,
            [
                (
                    "timestamp_coverage",
                    "timestamp_coverage",
                    _minimum_value(board, "timestamp_coverage"),
                    profile.get("timestamp_coverage"),
                    None,
                ),
                (
                    "trade_count",
                    "trade_count",
                    _minimum_value(board, "trade_count"),
                    profile.get("trades"),
                    None,
                ),
            ],
            rule_version=rules.rule_set_id,
        )
        stress = _scoped(scenario_board, strategy_id, version)
        if "scenario_role" in stress:
            stress = stress[stress["scenario_role"].astype(str).eq("stress")]
        profile_stress_alpha = profile.get("stress_alpha", -0.005)
        _append_compiled(
            rows,
            strategy_id,
            version,
            family,
            [
                (
                    "primary_alpha",
                    "annual_excess_return",
                    _minimum_value(pd.DataFrame([single]), "annual_excess_return"),
                    0.0,
                    None,
                ),
                (
                    "stress_alpha",
                    "annual_excess_return",
                    _minimum_value(stress, "annual_excess_return"),
                    profile_stress_alpha,
                    None,
                ),
            ],
            rule_version=rules.rule_set_id,
        )
        # Timestamp/PIT coverage is a hard data contract, not an economic
        # watch item.  Upgrade the compiled result when evidence is below the
        # minimum rather than allowing returns to mask it.
        for row in rows:
            if row["strategy_id"] != strategy_id or row["strategy_version"] != version:
                continue
            if row["rule_id"] == "timestamp_coverage":
                observed = row["observed_value"]
                if observed is None or float(observed) < float(
                    profile.get("timestamp_coverage", 0.999)
                ):
                    row["result"] = "BLOCKED"
                    row["reason_code"] = "intraday_timestamp_pit_coverage"
    else:
        rows.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": version,
                "evaluation_profile": family,
                "rule_id": "unknown_evaluation_profile",
                "period_label": "all",
                "source_board": "engineering_board",
                "metric_name": "evaluation_profile",
                "observed_value": family,
                "promote_threshold": "known_profile",
                "reject_threshold": None,
                "comparator": "in",
                "result": "BLOCKED",
                "reason_code": "UNKNOWN_EVALUATION_PROFILE",
                "evidence_status": "blocked",
                "rule_version": rules.rule_set_id,
            }
        )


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


def _compile_product_rows(
    rows: list[dict[str, Any]],
    strategy_id: str,
    version: str,
    family: str,
    board: pd.DataFrame,
    rules: RuleSet,
) -> None:
    scoped = _scoped(board, strategy_id, version)
    if not scoped.empty and "selected_exposure" in scoped.columns:
        selected = pd.to_numeric(scoped["selected_exposure"], errors="coerce").fillna(0.0)
        scoped = scoped.loc[selected.gt(0)]
    promote_threshold = 0.10
    reject_threshold = 0.15
    if scoped.empty:
        result = "INSUFFICIENT" if family != "relative_value" else "BLOCKED"
        observed = None
        evidence = "data_missing"
    else:
        observed = _maximum_value(scoped, "tracking_error")
        row_results: list[str] = []
        for _, item in scoped.iterrows():
            raw_pt = item.get("product_type", "domestic_equity")
            product_type = (
                "domestic_equity"
                if pd.isna(raw_pt) or not str(raw_pt).strip()
                else str(raw_pt).strip()
            )
            raw_ts = item.get("tracking_index_status", "required")
            tracking_status = (
                "required" if pd.isna(raw_ts) or not str(raw_ts).strip() else str(raw_ts).strip()
            )
            policy = rules.product_policies.get(product_type, {})
            p_thr = float(policy.get("tracking_error_promote", 0.10))
            r_thr = float(policy.get("tracking_error_reject", 0.15))
            promote_threshold = min(promote_threshold, p_thr)
            reject_threshold = min(reject_threshold, r_thr)
            te_val = pd.to_numeric(pd.Series([item.get("tracking_error")]), errors="coerce").iloc[0]
            if product_type == "commodity" and tracking_status == "not_applicable":
                row_results.append("NOT_APPLICABLE")
            else:
                row_results.append(
                    compare(
                        None if pd.isna(te_val) else float(te_val),
                        p_thr,
                        r_thr,
                        higher_is_better=False,
                    )
                )
        result = max(row_results, key=lambda r: _RESULT_SEVERITY.get(r, 5))
        evidence_values = (
            scoped["evidence_status"].fillna("data_missing").astype(str)
            if "evidence_status" in scoped.columns
            else pd.Series(["data_missing"], index=scoped.index)
        )
        evidence = (
            "blocked"
            if evidence_values.eq("blocked").any()
            else "data_missing"
            if evidence_values.isin({"data_missing", "insufficient_sample"}).any()
            else "ok"
        )
        if evidence == "blocked":
            result = "BLOCKED"
        elif evidence == "data_missing" and family == "relative_value":
            result = "BLOCKED"
    rows.append(
        {
            "strategy_id": strategy_id,
            "strategy_version": version,
            "evaluation_profile": family,
            "rule_id": "product_quality",
            "period_label": "all",
            "source_board": "product_quality_board",
            "metric_name": "tracking_error",
            "observed_value": observed,
            "promote_threshold": promote_threshold,
            "reject_threshold": reject_threshold,
            "comparator": "<=",
            "result": result,
            "reason_code": "product_quality",
            "evidence_status": evidence,
            "rule_version": rules.rule_set_id,
        }
    )
    if family == "relative_value":
        coverage = _minimum_value(scoped, "nav_iopv_coverage")
        coverage_promote = float(
            rules.evaluation_profiles["relative_value"].get("coverage_promote", 0.99)
        )
        coverage_block = float(
            rules.evaluation_profiles["relative_value"].get("coverage_block", 0.95)
        )
        if coverage is None or coverage < coverage_block:
            coverage_result = "BLOCKED"
        else:
            coverage_result = compare(
                coverage, coverage_promote, coverage_block, higher_is_better=True
            )
        _append_compiled(
            rows,
            strategy_id,
            version,
            family,
            [
                (
                    "nav_iopv_coverage",
                    "nav_iopv_coverage",
                    coverage,
                    coverage_promote,
                    coverage_block,
                )
            ],
            rule_version=rules.rule_set_id,
        )
        rows[-1]["result"] = coverage_result
        anomaly = _maximum_value(scoped, "unresolved_anomaly_count")
        anomaly_result = "BLOCKED" if anomaly is None or anomaly > 0 else "PASS"
        _append_compiled(
            rows,
            strategy_id,
            version,
            family,
            [("unresolved_reference_anomaly", "unresolved_anomaly_count", anomaly, 0.0, 0.0)],
            higher=False,
            rule_version=rules.rule_set_id,
        )
        rows[-1]["result"] = anomaly_result
    if not scoped.empty:
        product_types = scoped.get("product_type", pd.Series(dtype=object)).astype(str)
        if product_types.eq("cross_border").any():
            cb_scoped = scoped.loc[product_types.eq("cross_border")]
            stale_status = (
                cb_scoped["stale_threshold_status"].fillna("data_missing").astype(str)
                if "stale_threshold_status" in cb_scoped.columns
                else pd.Series(dtype=object)
            )
            stale_evidence = (
                cb_scoped["stale_ratio_evidence_status"].fillna("data_missing").astype(str)
                if "stale_ratio_evidence_status" in cb_scoped.columns
                else pd.Series(dtype=object)
            )
            stale_result = (
                "BLOCKED"
                if stale_status.empty
                or stale_status.eq("data_missing").any()
                or stale_evidence.isin({"data_missing", "blocked"}).any()
                or stale_status.eq("failed").any()
                else "PASS"
            )
            _append_compiled(
                rows,
                strategy_id,
                version,
                family,
                [
                    (
                        "cross_border_stale_underlying",
                        "stale_ratio",
                        _maximum_value(cb_scoped, "stale_ratio"),
                        0.0,
                        None,
                    )
                ],
                rule_version=rules.rule_set_id,
            )
            rows[-1]["result"] = stale_result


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


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result
