"""Artifact and review-board writers for admission runs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from ...config import AdmissionConfig
from ...core.io import read_table
from ...core.parsing import coerce_finite_float
from ...data.contracts import ETFDataProvider
from ...primitives import atomic_write_text
from ...review import (
    combo_marginal,
    combo_marginal_grid,
    cross_border_stale_board,
    etf_exposure_board,
    gate_counterfactual_board,
    period_board,
    pnl_overlap,
    premium_discount_board,
    product_quality_board,
    regime_review_board,
    relative_value_episode_board,
    tracking_error_board,
    weight_overlap,
    yearly_board,
)
from ..periodic import longitudinal_board
from .scenario import _ScenarioResult


def _write_portfolio_review_outputs(
    staging: Path,
    daily: pd.DataFrame,
    holdings: pd.DataFrame,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    provider: ETFDataProvider,
    config: AdmissionConfig,
    regime_daily: pd.DataFrame | None = None,
    nav_iopv: pd.DataFrame | None = None,
    v2_rules: bool = False,
    metrics_version: str = "",
) -> dict[str, pd.DataFrame]:
    """Persist ETF-specific and cross-strategy boards and return them to Decision."""
    strategy_keys = list(
        daily[["strategy_id", "strategy_version"]].drop_duplicates().itertuples(index=False)
        if not daily.empty
        else []
    )
    longitudinal_frames: list[pd.DataFrame] = []
    regime_frames: list[pd.DataFrame] = []
    normalized_regime = _normalize_regime_daily(regime_daily)
    for strategy_id, version in strategy_keys:
        subset = daily[daily["strategy_id"].eq(strategy_id) & daily["strategy_version"].eq(version)]
        longitudinal_frames.append(longitudinal_board(subset, cadence="month", min_sessions=5))
        regime_frames.append(
            regime_review_board(subset, normalized_regime).assign(
                strategy_id=strategy_id, strategy_version=version
            )
        )
    longitudinal = _stamp_review(
        _concat_or_empty(longitudinal_frames), config, metrics_version=metrics_version
    )
    regime = _stamp_review(_concat_or_empty(regime_frames), config, metrics_version=metrics_version)
    longitudinal.to_csv(staging / "longitudinal_board.csv", index=False)
    regime.to_csv(staging / "regime_review_board.csv", index=False)

    overlap_rows: list[dict[str, object]] = []
    marginal_rows: list[dict[str, object]] = []
    daily_groups = (
        {
            (str(strategy_id), str(version)): group
            for (strategy_id, version), group in daily.groupby(
                ["strategy_id", "strategy_version"], dropna=False
            )
        }
        if not daily.empty
        else {}
    )
    holding_groups = (
        {
            (str(strategy_id), str(version)): group
            for (strategy_id, version), group in holdings.groupby(
                ["strategy_id", "strategy_version"], dropna=False
            )
        }
        if not holdings.empty
        else {}
    )
    keys = sorted(daily_groups)
    for index, left_key in enumerate(keys):
        for right_key in keys[index + 1 :]:
            pnl = pnl_overlap(daily_groups[left_key], daily_groups[right_key])
            overlap_rows.append(
                {
                    "left_strategy_id": left_key[0],
                    "left_strategy_version": left_key[1],
                    "right_strategy_id": right_key[0],
                    "right_strategy_version": right_key[1],
                    **pnl,
                    "etf_weight_overlap": weight_overlap(
                        holding_groups.get(left_key, pd.DataFrame()),
                        holding_groups.get(right_key, pd.DataFrame()),
                    ),
                }
            )
            if v2_rules:
                grid = combo_marginal_grid(
                    daily_groups[left_key],
                    daily_groups[right_key],
                    strategy_id=right_key[0],
                    strategy_version=right_key[1],
                )
                same_crash = pnl.get("same_crash_day_ratio", 0.0)
                grid["same_crash_day_ratio"] = coerce_finite_float(same_crash, 0.0)
                grid["tracking_index_overlap"] = weight_overlap(
                    holding_groups.get(left_key, pd.DataFrame()),
                    holding_groups.get(right_key, pd.DataFrame()),
                    key="tracking_index_id",
                )
                grid["base_strategy_id"] = left_key[0]
                grid["candidate_strategy_id"] = right_key[0]
                marginal_rows.extend(grid.to_dict(orient="records"))
            else:
                marginal_rows.append(
                    {
                        "base_strategy_id": left_key[0],
                        "candidate_strategy_id": right_key[0],
                        **combo_marginal(daily_groups[left_key], daily_groups[right_key]),
                    }
                )
    overlap = _stamp_review(pd.DataFrame(overlap_rows), config, metrics_version=metrics_version)
    marginal = _stamp_review(pd.DataFrame(marginal_rows), config, metrics_version=metrics_version)
    overlap.to_csv(staging / "overlap_risk_board.csv", index=False)
    marginal.to_csv(staging / "combo_marginal_board.csv", index=False)

    # NAV/IOPV and index returns are optional datasets; absence is explicit evidence.
    prices_with_returns = prices.copy()
    if "return" not in prices_with_returns:
        prices_with_returns = prices_with_returns.sort_values(["security_code", "trade_date"])
        if "adj_factor" in prices_with_returns.columns:
            adj = pd.to_numeric(prices_with_returns["adj_factor"], errors="coerce").fillna(1.0)
            prices_with_returns["_eff_close"] = (
                pd.to_numeric(prices_with_returns["close"], errors="coerce") * adj
            )
            prices_with_returns["return"] = prices_with_returns.groupby("security_code")[
                "_eff_close"
            ].pct_change(fill_method=None)
            prices_with_returns = prices_with_returns.drop(columns=["_eff_close"])
        else:
            prices_with_returns["return"] = prices_with_returns.groupby("security_code")[
                "close"
            ].pct_change(fill_method=None)
    tracking_loader = getattr(provider, "tracking_benchmark_returns", None)
    tracking_benchmarks = (
        tracking_loader(config.start, config.end)
        if tracking_loader is not None
        else pd.DataFrame(columns=["trade_date", "benchmark_return"])
    )
    tracking_not_applicable = _tracking_not_applicable_codes(instruments)
    tracking = _stamp_review(
        tracking_error_board(
            prices_with_returns,
            tracking_benchmarks,
            not_applicable_codes=tracking_not_applicable,
        ),
        config,
        metrics_version=metrics_version,
    )
    premium_prices = _merge_nav_iopv(prices, nav_iopv)
    premium = _stamp_review(
        premium_discount_board(premium_prices), config, metrics_version=metrics_version
    )
    tracking.to_csv(staging / "tracking_error_board.csv", index=False)
    premium.to_csv(staging / "premium_discount_board.csv", index=False)
    episode_frames: list[pd.DataFrame] = []
    for strategy_id, version in strategy_keys:
        episode_frames.append(
            relative_value_episode_board(
                premium_prices,
                strategy_id=str(strategy_id),
                strategy_version=str(version),
            )
        )
    episodes = _stamp_review(
        _concat_or_empty(episode_frames), config, metrics_version=metrics_version
    )
    episodes.to_csv(staging / "relative_value_episode_board.csv", index=False)
    calendar_loader = getattr(provider, "underlying_calendar", None)
    underlying_calendar = (
        calendar_loader(config.start, config.end) if calendar_loader is not None else None
    )
    cross_border = _stamp_review(
        cross_border_stale_board(prices, instruments, underlying_calendar),
        config,
        metrics_version=metrics_version,
    )
    cross_border.to_csv(staging / "cross_border_stale_board.csv", index=False)
    quality_frames: list[pd.DataFrame] = []
    for strategy_id, version in strategy_keys:
        quality_frames.append(
            product_quality_board(
                instruments,
                tracking=tracking,
                premium=premium,
                stale=cross_border,
                strategy_id=str(strategy_id),
                strategy_version=str(version),
                selected_exposure=holdings.loc[
                    holdings["strategy_id"].astype(str).eq(str(strategy_id))
                    & holdings["strategy_version"].astype(str).eq(str(version))
                ]
                if not holdings.empty
                else pd.DataFrame(),
            )
        )
    quality = _stamp_review(
        _concat_or_empty(quality_frames), config, metrics_version=metrics_version
    )
    quality.to_csv(staging / "product_quality_board.csv", index=False)
    counterfactual_frames: list[pd.DataFrame] = []
    for strategy_id, version in strategy_keys:
        subset = daily[
            daily["strategy_id"].astype(str).eq(str(strategy_id))
            & daily["strategy_version"].astype(str).eq(str(version))
        ]
        intent_subset = pd.DataFrame()
        counterfactual_frames.append(
            gate_counterfactual_board(
                subset,
                intents=intent_subset,
                strategy_id=str(strategy_id),
                strategy_version=str(version),
            )
        )
    counterfactual = _stamp_review(
        _concat_or_empty(counterfactual_frames), config, metrics_version=metrics_version
    )
    counterfactual.to_csv(staging / "gate_counterfactual_board.csv", index=False)
    return {
        "longitudinal": longitudinal,
        "regime": regime,
        "overlap": overlap,
        "combo_marginal": marginal,
        "tracking_error": tracking,
        "premium_discount": premium,
        "relative_value_episode": episodes,
        "cross_border": cross_border,
        "product_quality": quality,
        "gate_counterfactual": counterfactual,
    }


def _concat_or_empty(frames: list[pd.DataFrame]) -> pd.DataFrame:
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _normalize_regime_daily(frame: pd.DataFrame | None) -> pd.DataFrame | None:
    """Normalize the catalog regime key without inventing review evidence."""
    if frame is None or frame.empty:
        return None
    if not {"trade_date", "regime_id"}.issubset(frame.columns):
        return None
    normalized = frame[["trade_date", "regime_id"]].copy()
    normalized["trade_date"] = pd.to_datetime(normalized["trade_date"], errors="coerce")
    normalized = normalized.rename(columns={"regime_id": "regime"})
    normalized = normalized.dropna(subset=["trade_date", "regime"])
    if normalized.empty or normalized["trade_date"].duplicated().any():
        return None
    return normalized


def _merge_nav_iopv(prices: pd.DataFrame, nav_iopv: pd.DataFrame | None) -> pd.DataFrame:
    """Attach frozen NAV/IOPV review fields without changing execution prices."""
    if nav_iopv is None or nav_iopv.empty:
        return prices
    required = {"trade_date", "security_code"}
    value_columns = [column for column in ("nav", "iopv") if column in nav_iopv.columns]
    if not required.issubset(nav_iopv.columns) or not value_columns:
        return prices
    values = nav_iopv[["trade_date", "security_code", *value_columns]].copy()
    values["trade_date"] = pd.to_datetime(values["trade_date"], errors="coerce")
    values["security_code"] = values["security_code"].astype(str)
    values = values.dropna(subset=["trade_date", "security_code"])
    if values.duplicated(["trade_date", "security_code"]).any():
        return prices
    base = prices.copy()
    base["trade_date"] = pd.to_datetime(base["trade_date"], errors="coerce")
    base["security_code"] = base["security_code"].astype(str)
    for column in value_columns:
        if column in base.columns:
            base = base.drop(columns=[column])
    return base.merge(
        values,
        on=["trade_date", "security_code"],
        how="left",
        validate="many_to_one",
    )


def _tracking_not_applicable_codes(instruments: pd.DataFrame) -> set[str]:
    """Return only explicitly declared non-index instruments."""
    required = {"security_code", "tracking_index_status"}
    if not required.issubset(instruments.columns):
        return set()
    codes = instruments.loc[
        instruments["tracking_index_status"].astype(str).eq("not_applicable"), "security_code"
    ]
    return {str(code) for code in codes}


def _load_trial_matrix(
    card: object, project_root: Path, bundle_root: Path | None
) -> pd.DataFrame | None:
    raw = getattr(card, "raw", {})
    evidence = raw.get("evidence", {}) if isinstance(raw, dict) else {}
    configured = evidence.get("trial_matrix_path") if isinstance(evidence, dict) else None
    if configured:
        path = Path(str(configured))
        path = path if path.is_absolute() else project_root / path
    elif bundle_root is not None:
        path = bundle_root / "evidence" / "trial_matrix.parquet"
    else:
        return None
    if path.exists():
        return pd.read_parquet(path)
    csv_path = path.with_suffix(".csv")
    return read_table(csv_path) if csv_path.exists() else None


def _stamp_review(
    frame: pd.DataFrame, config: AdmissionConfig, *, metrics_version: str = ""
) -> pd.DataFrame:
    stamped = frame.copy()
    stamped["run_id"] = config.run_id
    stamped["schema_version"] = "review_outputs/1.0"
    stamped["rule_version"] = config.decision_rule_set
    if metrics_version:
        stamped["metrics_version"] = metrics_version
    return stamped


def _write_scenario_outputs(directory: Path, result: _ScenarioResult) -> None:
    result.intents.to_parquet(directory / "target_portfolio_intent.parquet", index=False)
    result.snapshots.to_csv(directory / "intent_snapshots.csv", index=False)
    result.rejected.to_parquet(directory / "intent_rejections.parquet", index=False)
    result.execution.to_parquet(directory / "execution_board.parquet", index=False)
    result.execution.to_parquet(directory / "order_ledger.parquet", index=False)
    trades = (
        result.execution[result.execution["execution_status"].isin(["FILLED", "PARTIAL"])]
        if "execution_status" in result.execution
        else result.execution.copy()
    )
    trades.to_parquet(directory / "trade_ledger.parquet", index=False)
    result.holdings.to_parquet(directory / "holdings.parquet", index=False)
    result.cash.to_parquet(directory / "cash_ledger.parquet", index=False)
    result.rebalance.to_parquet(directory / "rebalance_ledger.parquet", index=False)
    result.daily.to_parquet(directory / "daily_portfolio_pnl.parquet", index=False)


def _write_primary_outputs(directory: Path, result: _ScenarioResult) -> None:
    _write_scenario_outputs(directory, result)
    if not result.daily.empty:
        start = str(pd.to_datetime(result.daily["trade_date"]).min().date())
        end = str(pd.to_datetime(result.daily["trade_date"]).max().date())
        period_board(result.daily, {"research": (start, end)}).to_csv(
            directory / "period_board.csv", index=False
        )
    yearly_board(result.daily).to_csv(directory / "yearly_board.csv", index=False)
    etf_exposure_board(result.holdings).to_csv(directory / "etf_exposure_board.csv", index=False)


def _write_report(path: Path, decisions: list[dict[str, Any]], config: AdmissionConfig) -> None:
    lines = [
        f"# ETF Admission Run `{config.run_id}`",
        "",
        f"- Mode: `{config.mode}`",
        f"- Primary scenario: `{config.primary_scenario}`",
        f"- Scenarios: `{', '.join(item.scenario_id for item in config.scenarios)}`",
        "",
        "## Decisions",
        "",
        "| Strategy | Version | Engineering | Decision | Reason |",
        "|---|---|---|---|---|",
    ]
    for decision in decisions:
        lines.append(
            "| {strategy_id} | {strategy_version} | {engineering_status} | "
            "{admission_decision} | {review_note} |".format(
                **{**decision, "review_note": decision.get("review_note", "")}
            )
        )
    lines.extend(
        [
            "",
            "This report is generated from the immutable run artifacts. "
            "It is not a production approval record.",
        ]
    )
    atomic_write_text(path, "\n".join(lines) + "\n", encoding="utf-8")
