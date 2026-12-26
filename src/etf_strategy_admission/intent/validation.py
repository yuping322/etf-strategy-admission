"""Strict TargetPortfolioIntent validation."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from ..core.parsing import normalize_trade_date
from ..models import DecisionContext
from ..runtime_spec import RuntimeSpec
from .models import INTENT_COLUMNS, IntentValidationResult, empty_intent_frame

_CASCADE_CRITICAL_RULES = frozenset(
    {"INVALID_WEIGHT", "PIT_LEAK", "UNKNOWN_ETF", "INVALID_INTENT_ID"}
)


def validate_intents(
    intents: pd.DataFrame,
    *,
    runtime: RuntimeSpec,
    context: DecisionContext,
    instruments: pd.DataFrame,
    previous_intents: pd.DataFrame | None = None,
    cash_target_weight: float | None = None,
    hard_risk_blocks: bool = True,
) -> IntentValidationResult:
    if intents.empty:
        return IntentValidationResult(empty_intent_frame(), pd.DataFrame(), status="READY")
    out = intents.reset_index(drop=True).copy()
    rejections: list[dict[str, Any]] = []
    warnings: list[str] = []

    def reject(mask: pd.Series, rule_id: str, message: str) -> None:
        for idx in out.index[mask.fillna(False)]:
            row = out.loc[idx].to_dict()
            row.update(
                {"row_index": idx, "rule_id": rule_id, "severity": "ERROR", "message": message}
            )
            rejections.append(row)

    missing = sorted(set(INTENT_COLUMNS) - set(out.columns))
    if missing:
        raise ValueError(f"intent missing columns: {missing}")

    invalid_intent_id = out["intent_id"].isna() | out["intent_id"].astype(str).str.strip().eq("")
    reject(
        invalid_intent_id,
        "INVALID_INTENT_ID",
        "intent_id must be non-empty",
    )
    reject(
        out["strategy_id"].ne(runtime.strategy_id),
        "STRATEGY_ID_MISMATCH",
        "strategy_id does not match RuntimeSpec",
    )
    reject(
        out["strategy_version"].ne(runtime.strategy_version),
        "STRATEGY_VERSION_MISMATCH",
        "strategy_version does not match RuntimeSpec",
    )
    reject(out["asset_type"].ne("etf"), "UNSUPPORTED_ASSET_TYPE", "only ETF assets are supported")
    weights_num = pd.to_numeric(out["target_weight"], errors="coerce")
    reject(
        weights_num.isna() | ~np.isfinite(weights_num) | weights_num.lt(0),
        "INVALID_WEIGHT",
        "target_weight must be finite and non-negative",
    )
    exposure_num = pd.to_numeric(out["exposure_multiplier"], errors="coerce")
    reject(
        exposure_num.isna()
        | ~np.isfinite(exposure_num)
        | exposure_num.lt(0)
        | exposure_num.gt(1),
        "INVALID_EXPOSURE",
        "exposure_multiplier must be finite and in [0,1]",
    )

    as_of_shanghai = _shanghai_date(out["as_of_date"])
    out["as_of_date"] = as_of_shanghai.dt.date
    for column in ("known_at", "decision_at", "effective_from"):
        out[column] = _utc_naive(out[column])
    reject(
        out["known_at"].isna() | out["decision_at"].isna() | out["effective_from"].isna(),
        "INVALID_TIME",
        "time fields must parse",
    )
    reject(out["known_at"] > out["decision_at"], "PIT_LEAK", "known_at must be <= decision_at")
    reject(
        out["decision_at"] >= out["effective_from"],
        "EXECUTION_TIME_LEAK",
        "decision_at must be before effective_from",
    )

    as_of_timestamp = normalize_trade_date(context.as_of_date)
    if "effective_from" in instruments:
        effective_from = _shanghai_date(instruments["effective_from"])
        instruments = instruments.loc[effective_from.isna() | effective_from.le(as_of_timestamp)]
    if "effective_to" in instruments:
        effective_to = _shanghai_date(instruments["effective_to"])
        instruments = instruments.loc[effective_to.isna() | effective_to.gt(as_of_timestamp)]
    known_codes = set(instruments["security_code"].astype(str))
    reject(
        ~out["security_code"].astype(str).isin(known_codes),
        "UNKNOWN_ETF",
        "security_code is absent from instrument master",
    )
    listing = instruments.copy()
    listing["security_code"] = listing["security_code"].astype(str)
    listing["listing_date"] = _shanghai_date(listing["listing_date"])
    listing_map = listing.set_index("security_code")["listing_date"].to_dict()
    not_listed = pd.Series(
        [
            (
                str(code) in listing_map
                and pd.notna(listing_map[str(code)])
                and pd.notna(as_of_val)
                and pd.Timestamp(listing_map[str(code)]) > pd.Timestamp(as_of_val)
            )
            for code, as_of_val in zip(out["security_code"], as_of_shanghai, strict=True)
        ],
        index=out.index,
        dtype=bool,
    )
    reject(not_listed, "NOT_LISTED", "ETF was not listed at as_of_date")
    if "delisting_date" in listing:
        listing["delisting_date"] = _shanghai_date(listing["delisting_date"])
        delisting_map = listing.set_index("security_code")["delisting_date"].to_dict()
        delisted = pd.Series(
            [
                (
                    str(code) in delisting_map
                    and pd.notna(delisting_map[str(code)])
                    and pd.notna(as_of_val)
                    and pd.Timestamp(delisting_map[str(code)]) <= pd.Timestamp(as_of_val)
                )
                for code, as_of_val in zip(out["security_code"], as_of_shanghai, strict=True)
            ],
            index=out.index,
            dtype=bool,
        )
        reject(delisted, "DELISTED", "ETF was delisted at or before as_of_date")

    duplicate = out.duplicated(["strategy_id", "strategy_version", "intent_id", "security_code"])
    reject(duplicate, "DUPLICATE_INTENT", "duplicate intent security row")

    group_keys = ["strategy_id", "strategy_version", "intent_id"]
    effective_weight = weights_num * exposure_num
    weight_sum = (
        out.assign(_w=weights_num.fillna(0.0))
        .groupby(group_keys, dropna=False)["_w"]
        .transform("sum")
    )
    effective_weight_sum = (
        out.assign(_ew=effective_weight.fillna(0.0))
        .groupby(group_keys, dropna=False)["_ew"]
        .transform("sum")
    )
    reject(
        weight_sum.gt(1.000000001) | effective_weight_sum.gt(1.000000001),
        "WEIGHT_SUM_EXCEEDED",
        "intent target weights exceed one",
    )
    if "cash_target_weight" in out.columns:
        cash_values = pd.to_numeric(out["cash_target_weight"], errors="coerce")
        reject(
            cash_values.isna() | cash_values.lt(0),
            "INVALID_CASH_WEIGHT",
            "cash_target_weight must be non-negative",
        )
        cash_by_intent = out.assign(_cash_target=cash_values).groupby(
            group_keys, dropna=False
        )["_cash_target"]
        cash_first = cash_by_intent.first()

        def intent_mask(key: tuple[object, ...]) -> pd.Series:
            mask = pd.Series(True, index=out.index)
            for column, value in zip(group_keys, key, strict=True):
                if pd.isna(value):
                    mask &= out[column].isna()
                else:
                    mask &= out[column].notna() & out[column].astype(str).eq(str(value))
            return mask

        cash_inconsistent = cash_by_intent.nunique(dropna=False).gt(1)
        for key in cash_inconsistent.index[cash_inconsistent]:
            reject(
                intent_mask(key),
                "INCONSISTENT_CASH_WEIGHT",
                "cash target differs within an intent",
            )
        weight_by_intent = (
            out.assign(_w=weights_num.fillna(0.0))
            .groupby(group_keys, dropna=False)["_w"]
            .sum()
        )
        bad_intents = (weight_by_intent + cash_first - 1.0).abs().gt(1e-8)
        for key in bad_intents.index[bad_intents]:
            reject(
                intent_mask(key),
                "TARGET_SUM_NOT_ONE",
                "risk and cash target weights must sum to one",
            )
    elif cash_target_weight is not None:
        reject(
            (weight_sum + float(cash_target_weight) - 1.0).abs().gt(1e-8),
            "TARGET_SUM_NOT_ONE",
            "risk and cash target weights must sum to one",
        )
    if runtime.max_single_etf_weight is not None:
        reject(
            effective_weight.gt(runtime.max_single_etf_weight + 1e-12),
            "SINGLE_WEIGHT_EXCEEDED",
            "single ETF effective weight exceeds risk budget",
        )

    risk_rows = _intent_risk_rows(
        out,
        runtime=runtime,
        previous_intents=previous_intents,
        cash_target_weight=cash_target_weight,
    )
    for risk in risk_rows:
        if risk["result"] != "RISK_BLOCKED" or not hard_risk_blocks:
            continue
        if risk["intent_id"] == "nan":
            mask = out["intent_id"].isna() | out["intent_id"].astype(str).eq("nan")
        else:
            mask = out["intent_id"].astype(str).eq(str(risk["intent_id"]))
        reject(mask, str(risk["rule_id"]), str(risk["reason_code"]))

    rejected = pd.DataFrame(rejections)
    if not rejected.empty:
        critical = rejected.loc[rejected["rule_id"].isin(_CASCADE_CRITICAL_RULES)]
        if not critical.empty:
            bad_intent_keys = {
                (
                    None if pd.isna(r["strategy_id"]) else str(r["strategy_id"]),
                    None if pd.isna(r["strategy_version"]) else str(r["strategy_version"]),
                    None if pd.isna(r["intent_id"]) else str(r["intent_id"]),
                )
                for _, r in critical.iterrows()
            }
            already_rejected = set(rejected["row_index"].tolist())
            cascade_mask = pd.Series(False, index=out.index)
            for idx, row in out.iterrows():
                if idx in already_rejected:
                    continue
                key = (
                    None if pd.isna(row["strategy_id"]) else str(row["strategy_id"]),
                    None if pd.isna(row["strategy_version"]) else str(row["strategy_version"]),
                    None if pd.isna(row["intent_id"]) else str(row["intent_id"]),
                )
                if key in bad_intent_keys:
                    cascade_mask.loc[idx] = True
            if cascade_mask.any():
                reject(
                    cascade_mask,
                    "INTENT_CASCADE_REJECTED",
                    "sibling row in intent failed critical validation",
                )
                rejected = pd.DataFrame(rejections)
    if rejected.empty:
        rejected = pd.DataFrame(
            columns=[*out.columns, "row_index", "rule_id", "severity", "message"]
        )
    bad_indices = set(rejected["row_index"].tolist())
    valid = out.loc[~out.index.isin(bad_indices)].copy()
    risk_blocked: list[str] = [
        str(row["rule_id"])
        for row in risk_rows
        if row["result"] == "RISK_BLOCKED" and hard_risk_blocks
    ]
    status = "DATA_BLOCKED" if risk_blocked else "READY"
    return IntentValidationResult(
        valid=valid,
        rejected=rejected,
        warnings=tuple(warnings),
        status=status,
        reason_codes=tuple(dict.fromkeys(risk_blocked)),
        risk_board=pd.DataFrame(risk_rows),
    )


def _intent_risk_rows(
    frame: pd.DataFrame,
    *,
    runtime: RuntimeSpec,
    previous_intents: pd.DataFrame | None,
    cash_target_weight: float | None,
) -> list[dict[str, object]]:
    """Evaluate concentration and turnover limits per immutable intent snapshot."""
    rows: list[dict[str, object]] = []
    keys = ["strategy_id", "strategy_version", "intent_id"]
    previous = previous_intents.copy() if previous_intents is not None else pd.DataFrame()
    for key, group in frame.groupby(keys, dropna=False):
        strategy_id, version, intent_id = (str(value) for value in key)
        risk = pd.to_numeric(group["target_weight"], errors="coerce") * pd.to_numeric(
            group["exposure_multiplier"], errors="coerce"
        )
        total = float(risk.sum())
        cash = (
            float(cash_target_weight) if cash_target_weight is not None else max(0.0, 1.0 - total)
        )
        checks: list[tuple[str, bool, str]] = []
        checks.append(
            ("RISK_EXPOSURE_SUM", total <= 1.0 + 1e-8, "gate-adjusted exposure exceeds one")
        )
        if runtime.max_portfolio_weight is not None:
            checks.append(
                (
                    "MAX_PORTFOLIO_WEIGHT",
                    runtime.allocation <= runtime.max_portfolio_weight + 1e-12,
                    "card allocation exceeds max_portfolio_weight",
                )
            )
        if runtime.max_single_etf_weight is not None:
            checks.append(
                (
                    "SINGLE_WEIGHT_EXCEEDED",
                    bool(risk.le(runtime.max_single_etf_weight + 1e-12).all()),
                    "single ETF effective weight exceeds risk budget",
                )
            )
        for column, limit, rule in (
            ("sleeve", runtime.max_sleeve_weight, "SLEEVE_CONCENTRATION"),
            ("tracking_index_id", runtime.max_underlying_weight, "UNDERLYING_CONCENTRATION"),
        ):
            if limit is not None:
                grouped_ew = group.assign(_ew=risk.fillna(0.0)).groupby(
                    column, dropna=False
                )["_ew"].sum()
                maximum = float(grouped_ew.max()) if not grouped_ew.empty else 0.0
                checks.append(
                    (rule, maximum <= limit + 1e-12, f"{column} concentration exceeds risk budget")
                )
        non_blank_clones = group.loc[
            group["clone_group_id"].notna()
            & group["clone_group_id"].astype(str).str.strip().ne("")
        ]
        clone_counts = non_blank_clones.groupby("clone_group_id", dropna=True)[
            "security_code"
        ].nunique()
        checks.append(
            (
                "CLONE_GROUP_OVERLAP",
                bool((clone_counts <= 1).all()),
                "a clone group selects more than one ETF",
            )
        )
        if runtime.max_monthly_turnover is not None and not previous.empty:
            if "as_of_date" in previous.columns:
                history = previous.copy()
                history["as_of_date"] = pd.to_datetime(history["as_of_date"], errors="coerce")
                dates = sorted(history["as_of_date"].dropna().unique())[-21:]
                history = history.loc[history["as_of_date"].isin(dates)]
                old = history.groupby("security_code", dropna=False)["target_weight"].mean()
            else:
                old = previous.groupby("security_code", dropna=False)["target_weight"].sum()
            new = group.groupby("security_code", dropna=False)["target_weight"].sum()
            turnover = float(new.subtract(old, fill_value=0.0).abs().sum())
            checks.append(
                (
                    "MONTHLY_TURNOVER_EXCEEDED",
                    turnover <= runtime.max_monthly_turnover + 1e-12,
                    "rolling 21-session turnover exceeds risk budget",
                )
            )
        else:
            turnover = float("nan")
        failed = [item for item in checks if not item[1]]
        rows.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": version,
                "intent_id": intent_id,
                "target_risk_weight": float(
                    pd.to_numeric(group["target_weight"], errors="coerce").sum()
                ),
                "gate_adjusted_exposure": total,
                "cash_target_weight": cash,
                "max_single_etf_weight": runtime.max_single_etf_weight,
                "max_sleeve_weight": runtime.max_sleeve_weight,
                "max_underlying_weight": runtime.max_underlying_weight,
                "max_monthly_turnover": runtime.max_monthly_turnover,
                "observed_monthly_turnover": turnover,
                "result": "RISK_BLOCKED" if failed else "PASS",
                "rule_id": failed[0][0] if failed else "INTENT_RISK_BUDGET",
                "reason_code": failed[0][2] if failed else "all_intent_risk_limits_passed",
                "failed_rule_ids": ";".join(item[0] for item in failed),
                "evidence_status": "ok",
            }
        )
    return rows


def _utc_naive(values: pd.Series) -> pd.Series:
    """Normalize naive (Asia/Shanghai) and tz-aware timestamps to UTC-naive."""
    if values.empty:
        return pd.Series(dtype="datetime64[ns]", index=values.index)
    if isinstance(values.dtype, pd.DatetimeTZDtype):
        return values.dt.tz_convert("UTC").dt.tz_localize(None)
    if pd.api.types.is_datetime64_any_dtype(values.dtype):
        return (
            values.dt.tz_localize(
                "Asia/Shanghai", ambiguous="NaT", nonexistent="shift_forward"
            )
            .dt.tz_convert("UTC")
            .dt.tz_localize(None)
        )

    def _convert(value: Any) -> pd.Timestamp:
        if pd.isna(value):
            return pd.NaT
        ts = pd.to_datetime(value, errors="coerce")
        if pd.isna(ts):
            return pd.NaT
        if ts.tzinfo is None:
            ts = ts.tz_localize(
                "Asia/Shanghai", ambiguous="NaT", nonexistent="shift_forward"
            )
        return ts.tz_convert("UTC").tz_localize(None)

    return pd.Series([_convert(v) for v in values], index=values.index, dtype="datetime64[ns]")


def _shanghai_date(values: pd.Series) -> pd.Series:
    """Normalize timestamps to Asia/Shanghai midnight (tz-naive) for date comparison."""
    utc_naive = _utc_naive(values)
    if utc_naive.empty:
        return utc_naive
    return (
        utc_naive.dt.tz_localize("UTC")
        .dt.tz_convert("Asia/Shanghai")
        .dt.normalize()
        .dt.tz_localize(None)
    )
