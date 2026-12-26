"""Review board construction."""

from __future__ import annotations

from typing import Any

import pandas as pd

from ..core.metrics import TRADING_DAYS_PER_YEAR
from ..core.parsing import normalize_trade_date, require_trade_date
from .metrics import metrics


def single_strategy_board(
    daily: pd.DataFrame,
    *,
    strategy_id: str,
    strategy_version: str,
    scenario_id: str,
    holdings: pd.DataFrame | None = None,
    period_label: str = "research",
) -> pd.DataFrame:
    row: dict[str, Any] = {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "scenario_id": scenario_id,
        "period_label": period_label,
        "n_observations": int(len(daily)),
        "evidence_status": "ok" if not daily.empty else "data_missing",
    }
    row.update(metrics(daily))
    if not daily.empty:
        row["active_day_rate"] = float(daily["is_active"].mean())
        row["avg_target_drift"] = float(daily["actual_target_drift"].mean())
        row["max_target_drift"] = float(daily["actual_target_drift"].max())
        row["target_drift_p50"] = float(daily["actual_target_drift"].quantile(0.50))
        row["target_drift_p95"] = float(daily["actual_target_drift"].quantile(0.95))
        row["target_drift_max"] = float(daily["actual_target_drift"].max())
        row["max_capital_usage"] = float(daily["capital_usage"].max())
    else:
        row.update(
            {
                "active_day_rate": 0.0,
                "avg_target_drift": 0.0,
                "max_target_drift": 0.0,
                "target_drift_p50": 0.0,
                "target_drift_p95": 0.0,
                "target_drift_max": 0.0,
                "max_capital_usage": 0.0,
            }
        )
    row.update(_exposure_metrics(holdings))
    return pd.DataFrame([row])


def _max_group_weight(frame: pd.DataFrame, column: str) -> float:
    if frame.empty or column not in frame.columns or "actual_weight" not in frame.columns:
        return 0.0
    grouped = frame.groupby(column, dropna=False)["actual_weight"].sum()
    if grouped.empty:
        return 0.0
    value = grouped.max()
    return float(value) if pd.notna(value) else 0.0


def _exposure_metrics(holdings: pd.DataFrame | None) -> dict[str, Any]:
    if holdings is None or holdings.empty:
        return {
            "top_etf_contribution": 0.0,
            "clone_concentration": 0.0,
            "index_concentration": 0.0,
            "sleeve_concentration": 0.0,
            "evidence_status_exposure": "data_missing",
        }
    latest_date = holdings["trade_date"].max()
    latest = holdings[holdings["trade_date"].eq(latest_date)].copy()
    if latest.empty:
        return {
            "top_etf_contribution": 0.0,
            "clone_concentration": 0.0,
            "index_concentration": 0.0,
            "sleeve_concentration": 0.0,
            "evidence_status_exposure": "data_missing",
        }
    weights = pd.to_numeric(latest["actual_weight"], errors="coerce").clip(lower=0.0)
    top_val = weights.max() if not weights.empty else 0.0
    return {
        "top_etf_contribution": float(top_val) if pd.notna(top_val) else 0.0,
        "clone_concentration": _max_group_weight(latest, "clone_group_id"),
        "index_concentration": _max_group_weight(latest, "tracking_index_id"),
        "sleeve_concentration": _max_group_weight(latest, "sleeve"),
        "evidence_status_exposure": "ok",
    }


def execution_board(
    execution: pd.DataFrame, *, strategy_id: str, strategy_version: str, scenario_id: str
) -> pd.DataFrame:
    if execution.empty:
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "scenario_id": scenario_id,
                    "n_orders": 0,
                    "fill_ratio": 1.0,
                    "rejected_orders": 0,
                    "evidence_status": "not_applicable",
                }
            ]
        )
    return pd.DataFrame(
        [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "scenario_id": scenario_id,
                "n_orders": int(len(execution)),
                "fill_ratio": float(
                    pd.to_numeric(execution["filled_notional"], errors="coerce").abs().sum()
                    / pd.to_numeric(execution["requested_notional"], errors="coerce").abs().sum()
                )
                if float(
                    pd.to_numeric(execution["requested_notional"], errors="coerce").abs().sum()
                )
                > 0
                else 1.0,
                "notional_fill_ratio": float(
                    pd.to_numeric(execution["filled_notional"], errors="coerce").abs().sum()
                    / pd.to_numeric(execution["requested_notional"], errors="coerce").abs().sum()
                )
                if float(
                    pd.to_numeric(execution["requested_notional"], errors="coerce").abs().sum()
                )
                > 0
                else 1.0,
                "rejected_orders": int(
                    (~execution["execution_status"].isin(["FILLED", "PARTIAL"])).sum()
                ),
                "partial_orders": int(execution["execution_status"].eq("PARTIAL").sum()),
                "filled_notional": float(
                    pd.to_numeric(execution["filled_notional"], errors="coerce").abs().sum()
                ),
                "requested_notional": float(
                    pd.to_numeric(execution["requested_notional"], errors="coerce").abs().sum()
                ),
                "evidence_status": "ok",
            }
        ]
    )


def period_board(daily: pd.DataFrame, periods: dict[str, tuple[str, str]]) -> pd.DataFrame:
    """Evaluate frozen named periods without changing the underlying daily ledger."""
    rows: list[dict[str, Any]] = []
    dates = normalize_trade_date(daily.get("trade_date", pd.Series(dtype="datetime64[ns]")))
    for label, (start, end) in periods.items():
        mask = dates.between(require_trade_date(start, "start"), require_trade_date(end, "end"))
        sub = daily.loc[mask]
        period_metrics = metrics(sub)
        if "full_benchmark_excess" in sub.columns:
            if sub.empty:
                period_metrics["annual_excess_return"] = float("nan")
            else:
                excess = pd.to_numeric(sub["full_benchmark_excess"], errors="coerce").fillna(0.0)
                excess_nav = (1.0 + excess).cumprod()
                terminal = float(excess_nav.iloc[-1])
                period_metrics["annual_excess_return"] = (
                    -1.0
                    if terminal <= 0.0
                    else float(terminal ** (TRADING_DAYS_PER_YEAR / max(len(excess), 1)) - 1.0)
                )
        rows.append(
            {
                "period_label": label,
                "start": start,
                "end": end,
                "n_observations": int(len(sub)),
                "evidence_status": "ok" if not sub.empty else "data_missing",
                **period_metrics,
            }
        )
    return pd.DataFrame(rows)


def yearly_board(daily: pd.DataFrame) -> pd.DataFrame:
    if daily.empty or "trade_date" not in daily:
        return pd.DataFrame(columns=["year", "n_observations", "evidence_status"])
    dates = normalize_trade_date(daily["trade_date"])
    rows = []
    for year, sub in daily.assign(_year=dates.dt.year).groupby("_year"):
        rows.append(
            {
                "year": int(year),
                "n_observations": int(len(sub)),
                "evidence_status": "ok",
                **metrics(sub),
            }
        )
    return pd.DataFrame(rows)


def etf_exposure_board(holdings: pd.DataFrame) -> pd.DataFrame:
    """Summarize latest ETF, clone, index and sleeve exposures."""
    required = {
        "trade_date",
        "actual_weight",
        "security_code",
        "clone_group_id",
        "tracking_index_id",
        "sleeve",
    }
    if holdings.empty or not required.issubset(holdings.columns):
        return pd.DataFrame(
            [
                {
                    "exposure_type": "unknown",
                    "exposure_id": "",
                    "actual_weight": 0.0,
                    "evidence_status": "data_missing",
                }
            ]
        )
    latest = holdings[holdings["trade_date"].eq(holdings["trade_date"].max())]
    frames = []
    for column, exposure_type in (
        ("security_code", "etf"),
        ("clone_group_id", "clone_group"),
        ("tracking_index_id", "tracking_index"),
        ("sleeve", "sleeve"),
    ):
        grouped = latest.groupby(column, dropna=False)["actual_weight"].sum().reset_index()
        grouped.columns = ["exposure_id", "actual_weight"]
        grouped["exposure_type"] = exposure_type
        grouped["evidence_status"] = "ok"
        frames.append(grouped)
    return pd.concat(frames, ignore_index=True)[
        ["exposure_type", "exposure_id", "actual_weight", "evidence_status"]
    ]
