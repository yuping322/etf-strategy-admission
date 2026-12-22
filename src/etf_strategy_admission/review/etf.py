"""ETF-specific review boards.

These functions consume frozen market/ledger tables and return evidence
tables.  They never modify strategy parameters or lifecycle state.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from ..core.metrics import TRADING_DAYS_PER_YEAR
from .metrics import max_drawdown
from .overfitting import trial_census


def _parse_bool_series(values: pd.Series) -> pd.Series:
    """Strictly parse booleans; NaN, 'false', '0', 'no', '' evaluate to False."""

    def _one(value: Any) -> bool:
        if pd.isna(value):
            return False
        if isinstance(value, (bool, np.bool_)):
            return bool(value)
        if isinstance(value, (int, np.integer, float, np.floating)):
            return bool(value != 0)
        text = str(value).strip().lower()
        if text in {"true", "1", "yes", "y", "t"}:
            return True
        if text in {"false", "0", "no", "n", "f", "", "none", "nan", "null"}:
            return False
        return False

    return pd.Series([_one(v) for v in values], index=values.index, dtype=bool)


def _normalize_trade_date(values: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(values, errors="coerce")
    if isinstance(parsed.dtype, pd.DatetimeTZDtype):
        parsed = parsed.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    return parsed.dt.normalize()


def tracking_error_board(
    etf_returns: pd.DataFrame,
    benchmark_returns: pd.DataFrame,
    *,
    code_column: str = "security_code",
    date_column: str = "trade_date",
    return_column: str = "return",
    benchmark_column: str = "benchmark_return",
    periods_per_year: int = TRADING_DAYS_PER_YEAR,
    not_applicable_codes: set[str] | None = None,
) -> pd.DataFrame:
    """Calculate ETF-vs-index tracking error with explicit evidence status."""
    required_etf = {code_column, date_column, return_column}
    required_benchmark = {date_column, benchmark_column}
    if (
        not required_etf.issubset(etf_returns.columns)
        or not required_benchmark.issubset(benchmark_returns.columns)
        or benchmark_returns.empty
    ):
        return pd.DataFrame(
            [
                {
                    "security_code": "",
                    "tracking_error": np.nan,
                    "mean_excess_return": np.nan,
                    "observations": 0,
                    "evidence_status": "data_missing",
                }
            ]
        )
    benchmark_columns = [date_column, benchmark_column]
    join_on = [date_column]
    if code_column in benchmark_returns.columns:
        benchmark_columns.insert(1, code_column)
        join_on.insert(0, code_column)
    benchmark = benchmark_returns[benchmark_columns].copy()
    benchmark[date_column] = _normalize_trade_date(benchmark[date_column])
    rows: list[dict[str, Any]] = []
    not_applicable_codes = {str(code) for code in (not_applicable_codes or set())}
    for code, group in etf_returns.groupby(code_column):
        if str(code) in not_applicable_codes:
            rows.append(
                {
                    "security_code": str(code),
                    "tracking_error": np.nan,
                    "mean_excess_return": np.nan,
                    "observations": 0,
                    "evidence_status": "not_applicable",
                }
            )
            continue
        frame = group[[date_column, return_column]].copy()
        frame[date_column] = _normalize_trade_date(frame[date_column])
        if code_column in benchmark.columns:
            frame[code_column] = str(code)
        joined = frame.merge(benchmark, on=join_on, how="inner")
        excess = pd.to_numeric(joined[return_column], errors="coerce") - pd.to_numeric(
            joined[benchmark_column], errors="coerce"
        )
        excess = excess.dropna()
        if len(excess) < 2:
            rows.append(
                {
                    "security_code": str(code),
                    "tracking_error": np.nan,
                    "mean_excess_return": np.nan,
                    "observations": int(len(excess)),
                    "evidence_status": "insufficient_sample",
                }
            )
            continue
        rows.append(
            {
                "security_code": str(code),
                "tracking_error": float(excess.std(ddof=1) * np.sqrt(periods_per_year)),
                "mean_excess_return": float(excess.mean() * periods_per_year),
                "observations": int(len(excess)),
                "evidence_status": "ok",
            }
        )
    return pd.DataFrame(rows)


def premium_discount_board(
    frame: pd.DataFrame,
    *,
    code_column: str = "security_code",
    date_column: str = "trade_date",
    close_column: str = "close",
    nav_column: str = "nav",
) -> pd.DataFrame:
    """Summarize ETF market price premium/discount to NAV or IOPV."""
    effective_close = (
        "raw_close"
        if close_column == "close" and "raw_close" in frame.columns
        else close_column
    )
    reference_column = nav_column if nav_column in frame.columns else "iopv"
    required = {code_column, date_column, effective_close, reference_column}
    if frame.empty or not required.issubset(frame.columns):
        return pd.DataFrame(
            [
                {
                    "security_code": "",
                    "mean_premium_discount": np.nan,
                    "max_abs_premium_discount": np.nan,
                    "nav_iopv_coverage": 0.0,
                    "unresolved_anomaly_count": 0,
                    "observations": 0,
                    "evidence_status": "data_missing",
                }
            ]
        )
    data = frame.copy()
    data["premium_discount"] = (
        pd.to_numeric(data[effective_close], errors="coerce")
        / pd.to_numeric(data[reference_column], errors="coerce")
        - 1.0
    )
    rows: list[dict[str, Any]] = []
    for code, group in data.groupby(code_column, dropna=False):
        reference_values = pd.to_numeric(group[reference_column], errors="coerce")
        close_values = pd.to_numeric(group[effective_close], errors="coerce")
        values = group["premium_discount"].replace([np.inf, -np.inf], np.nan).dropna()
        invalid_reference = bool(reference_values.le(0).fillna(True).any())
        invalid_close = bool(close_values.le(0).fillna(False).any())
        missing_close = bool(close_values.isna().any())
        coverage = float(reference_values.gt(0).mean()) if len(reference_values) else 0.0
        if invalid_reference or invalid_close:
            evidence_status = "blocked"
            anomaly_code = "INVALID_NAV_IOPV" if invalid_reference else "INVALID_CLOSE"
            anomaly_count = int(invalid_reference) + int(invalid_close)
        elif missing_close:
            evidence_status = "data_missing"
            anomaly_code = ""
            anomaly_count = 0
        elif len(values) < 2:
            evidence_status = "insufficient_sample"
            anomaly_code = ""
            anomaly_count = 0
        else:
            evidence_status = "ok"
            anomaly_code = ""
            anomaly_count = 0
        rows.append(
            {
                "security_code": "" if pd.isna(code) else str(code),
                "mean_premium_discount": float(values.mean()) if not values.empty else np.nan,
                "max_abs_premium_discount": (
                    float(values.abs().max()) if not values.empty else np.nan
                ),
                "nav_iopv_coverage": coverage,
                "observations": int(len(values)),
                "reference_type": reference_column,
                "evidence_status": evidence_status,
                "anomaly_code": anomaly_code,
                "unresolved_anomaly_count": anomaly_count,
            }
        )
    return pd.DataFrame(rows)


def product_quality_board(
    instruments: pd.DataFrame,
    *,
    tracking: pd.DataFrame | None = None,
    premium: pd.DataFrame | None = None,
    stale: pd.DataFrame | None = None,
    strategy_id: str = "",
    strategy_version: str = "",
    selected_exposure: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Join product identity and data-quality evidence into one board.

    Missing NAV/IOPV is diagnostic for ordinary trend profiles but is a hard
    evidence failure for Relative Value; the caller's RuleSet decides the
    economic consequence.
    """
    tracking = tracking if tracking is not None else pd.DataFrame()
    premium = premium if premium is not None else pd.DataFrame()
    stale = stale if stale is not None else pd.DataFrame()
    selected = selected_exposure if selected_exposure is not None else pd.DataFrame()
    if instruments.empty or "security_code" not in instruments:
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "evidence_status": "data_missing",
                }
            ]
        )
    frame = instruments.copy()
    frame["security_code"] = frame["security_code"].astype(str)
    if "product_type" not in frame:
        frame["product_type"] = "domestic_equity"
    if "cross_border" not in frame:
        frame["cross_border"] = False
    else:
        frame["cross_border"] = _parse_bool_series(frame["cross_border"])
    if "underlying_market_id" not in frame:
        frame["underlying_market_id"] = frame.get(
            "tracking_index_id", pd.Series("", index=frame.index)
        )
    if "currency" not in frame:
        frame["currency"] = "CNY"
    if "tracking_index_status" not in frame:
        tracking_index = frame.get("tracking_index_id", pd.Series("", index=frame.index))
        frame["tracking_index_status"] = tracking_index.map(
            lambda value: (
                "not_applicable" if pd.isna(value) or str(value).strip() == "" else "required"
            )
        )
    for name, source in (
        ("tracking_error", tracking),
        ("mean_premium_discount", premium),
        ("stale_ratio", stale),
    ):
        if not source.empty and "security_code" in source and name in source:
            src = source.copy()
            src["security_code"] = src["security_code"].astype(str)
            extra: list[str] = []
            if name == "stale_ratio":
                extra.extend(
                    column
                    for column in ("max_stale_days", "stale_threshold_status")
                    if column in src
                )
            frame = frame.merge(
                src[["security_code", name, "evidence_status", *extra]].rename(
                    columns={"evidence_status": f"{name}_evidence_status"}
                ),
                on="security_code",
                how="left",
            )
            frame[f"{name}_evidence_status"] = frame[f"{name}_evidence_status"].fillna(
                "data_missing"
            )
            if "stale_threshold_status" in extra:
                frame["stale_threshold_status"] = frame["stale_threshold_status"].fillna(
                    "data_missing"
                )
        else:
            frame[name] = float("nan")
            frame[f"{name}_evidence_status"] = "data_missing"
    # Coverage and anomaly fields are optional in the upstream board.  Keep
    # them as explicit columns so Relative Value can distinguish an absent
    # reference feed from a healthy feed with no premium anomaly.
    if "nav_iopv_coverage" not in frame:
        if not premium.empty and "security_code" in premium and "nav_iopv_coverage" in premium:
            prem_src = premium.copy()
            prem_src["security_code"] = prem_src["security_code"].astype(str)
            frame = frame.merge(
                prem_src[
                    [
                        "security_code",
                        "nav_iopv_coverage",
                        *(
                            ["unresolved_anomaly_count"]
                            if "unresolved_anomaly_count" in prem_src
                            else []
                        ),
                    ]
                ],
                on="security_code",
                how="left",
                validate="many_to_one",
            )
        else:
            frame["nav_iopv_coverage"] = float("nan")
    if "unresolved_anomaly_count" not in frame:
        frame["unresolved_anomaly_count"] = float("nan") if premium.empty else 0.0
    if "max_stale_days" not in frame:
        frame["max_stale_days"] = float("nan")
    if "stale_threshold_status" not in frame:
        frame["stale_threshold_status"] = "data_missing"
    if not selected.empty and "security_code" in selected and "actual_weight" in selected:
        sel = selected.copy()
        sel["security_code"] = sel["security_code"].astype(str)
        weights = (
            sel.groupby("security_code", dropna=False)["actual_weight"]
            .sum()
            .rename("selected_exposure")
        )
        frame = frame.merge(weights, on="security_code", how="left")
    else:
        frame["selected_exposure"] = 0.0
    frame["selected_exposure"] = frame["selected_exposure"].fillna(0.0)
    frame["strategy_id"] = strategy_id
    frame["strategy_version"] = strategy_version
    frame["reference_age"] = frame.get("reference_age", float("nan"))
    status_columns = [column for column in frame.columns if column.endswith("evidence_status")]

    def _aggregate_status(row: pd.Series) -> str:
        normalized = [
            "data_missing"
            if pd.isna(v) or not str(v).strip() or str(v).strip().lower() == "nan"
            else str(v).strip()
            for v in row
        ]
        if any(s == "blocked" for s in normalized):
            return "blocked"
        if any(s not in {"ok", "not_applicable"} for s in normalized):
            return "data_missing"
        return "ok"

    frame["evidence_status"] = frame[status_columns].apply(_aggregate_status, axis=1)
    return frame[
        [
            "strategy_id",
            "strategy_version",
            "security_code",
            "product_type",
            "cross_border",
            "underlying_market_id",
            "currency",
            "tracking_index_status",
            "tracking_error",
            "reference_age",
            "mean_premium_discount",
            "stale_ratio",
            "max_stale_days",
            "stale_threshold_status",
            "nav_iopv_coverage",
            "unresolved_anomaly_count",
            "selected_exposure",
            "evidence_status",
        ]
    ]


def gate_counterfactual_board(
    daily: pd.DataFrame,
    *,
    always_on_daily: pd.DataFrame | None = None,
    intents: pd.DataFrame | None = None,
    strategy_id: str = "",
    strategy_version: str = "",
) -> pd.DataFrame:
    """Compare gate results with an always-on account without recalculating signals."""
    if always_on_daily is None or always_on_daily.empty or daily.empty:
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "evidence_status": "data_missing",
                    "reason_code": "ALWAYS_ON_LEDGER_REQUIRED",
                }
            ]
        )
    required = {"trade_date", "net_return"}
    if not required.issubset(always_on_daily.columns) or not required.issubset(daily.columns):
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "evidence_status": "data_missing",
                    "reason_code": "ALWAYS_ON_LEDGER_REQUIRED",
                }
            ]
        )
    left = daily[["trade_date", "net_return"]].copy()
    right = always_on_daily[["trade_date", "net_return"]].copy()
    left["trade_date"] = _normalize_trade_date(left["trade_date"])
    right["trade_date"] = _normalize_trade_date(right["trade_date"])
    left = left.dropna(subset=["trade_date"])
    right = right.dropna(subset=["trade_date"])
    joined = left.merge(
        right,
        on="trade_date",
        suffixes=("_gated", "_always_on"),
        validate="one_to_one",
    )
    if joined.empty:
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "evidence_status": "insufficient_sample",
                }
            ]
        )
    gated_nav = (1.0 + joined["net_return_gated"].fillna(0.0)).cumprod()
    always_nav = (1.0 + joined["net_return_always_on"].fillna(0.0)).cumprod()
    gate_dd = max_drawdown(gated_nav)
    always_dd = max_drawdown(always_nav)
    gate_sharpe = _annualized_sharpe(joined["net_return_gated"])
    always_sharpe = _annualized_sharpe(joined["net_return_always_on"])
    if intents is not None and "gate_state" in intents:
        state_frame = intents.copy()
        state_date = "as_of_date" if "as_of_date" in state_frame else "trade_date"
        if state_date in state_frame:
            state_frame[state_date] = pd.to_datetime(state_frame[state_date], errors="coerce")
            state_frame = state_frame.sort_values(state_date).drop_duplicates(state_date)
        states = state_frame["gate_state"].astype(str)
    else:
        state_frame = pd.DataFrame()
        states = pd.Series(dtype=str)
    risk_off = int(states.eq("RISK_OFF").sum())
    episodes = (
        int((states.eq("RISK_OFF") & states.shift(1).ne("RISK_OFF")).sum())
        if not states.empty
        else 0
    )
    multiplier = (
        float(state_frame.loc[states.eq("RISK_OFF"), "exposure_multiplier"].mean())
        if not state_frame.empty
        and not states.empty
        and "exposure_multiplier" in state_frame
        and risk_off
        else float("nan")
    )
    switches = (
        int(states.ne(states.shift(1)).sum() - (1 if not states.empty else 0))
        if not states.empty
        else 0
    )
    always_terminal = float((1.0 + joined["net_return_always_on"].fillna(0.0)).prod())
    gated_terminal = float((1.0 + joined["net_return_gated"].fillna(0.0)).prod())
    always_ann = (
        -1.0
        if always_terminal <= 0.0
        else float(always_terminal ** (TRADING_DAYS_PER_YEAR / max(len(joined), 1)) - 1.0)
    )
    gated_ann = (
        -1.0
        if gated_terminal <= 0.0
        else float(gated_terminal ** (TRADING_DAYS_PER_YEAR / max(len(joined), 1)) - 1.0)
    )
    return pd.DataFrame(
        [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "delta_sharpe": gate_sharpe - always_sharpe,
                "delta_max_drawdown": gate_dd - always_dd,
                "annual_return_sacrifice": float(always_ann - gated_ann),
                "risk_off_days": risk_off,
                "risk_off_episodes": episodes,
                "risk_off_mean_exposure_multiplier": multiplier,
                "switches_per_year": switches * TRADING_DAYS_PER_YEAR / max(len(joined), 1),
                "evidence_status": "ok",
            }
        ]
    )


def _annualized_sharpe(returns: pd.Series) -> float:
    values = pd.to_numeric(returns, errors="coerce").dropna()
    std = float(values.std(ddof=1)) if len(values) > 1 else 0.0
    return float(values.mean() / std * np.sqrt(TRADING_DAYS_PER_YEAR)) if std > 0 else 0.0


def relative_value_episode_board(
    frame: pd.DataFrame,
    *,
    code_column: str = "security_code",
    date_column: str = "trade_date",
    premium_column: str = "premium_discount",
    close_threshold: float = 0.001,
    max_days: int = 5,
    strategy_id: str = "",
    strategy_version: str = "",
) -> pd.DataFrame:
    """Build deterministic D1/D3/D5 closure episodes for NAV discount signals."""
    data = frame.copy()
    if code_column not in data or date_column not in data:
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "evidence_status": "blocked",
                    "reason_code": "EPISODE_KEYS_REQUIRED",
                }
            ]
        )
    reference = "nav" if "nav" in data else "iopv" if "iopv" in data else ""
    if not reference:
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "evidence_status": "blocked",
                    "reason_code": "NAV_IOPV_REQUIRED",
                }
            ]
        )
    if premium_column not in data:
        if "close" not in data:
            return pd.DataFrame(
                [
                    {
                        "strategy_id": strategy_id,
                        "strategy_version": strategy_version,
                        "evidence_status": "blocked",
                        "reason_code": "NAV_IOPV_REQUIRED",
                    }
                ]
            )
        data[premium_column] = (
            pd.to_numeric(data["close"], errors="coerce")
            / pd.to_numeric(data[reference], errors="coerce")
            - 1.0
        )
    reference_values = pd.to_numeric(data[reference], errors="coerce")
    if reference_values.isna().any() or reference_values.le(0).any():
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "evidence_status": "blocked",
                    "reason_code": "INVALID_NAV_IOPV",
                }
            ]
        )
    data[date_column] = pd.to_datetime(data[date_column], errors="coerce")
    data = data.sort_values([code_column, date_column]).dropna(subset=[date_column, premium_column])
    episode_rows: list[dict[str, object]] = []
    for code, group in data.groupby(code_column, dropna=False):
        values = group[premium_column].astype(float).to_numpy()
        dates = group[date_column].tolist()
        for index, value in enumerate(values):
            if abs(value) <= close_threshold:
                continue
            prior = values[index - 1] if index else 0.0
            if abs(prior) > close_threshold:
                continue
            end = min(len(values), index + max_days + 1)
            close_index = next(
                (
                    candidate
                    for candidate in range(index + 1, end)
                    if abs(values[candidate]) <= close_threshold
                ),
                None,
            )
            closure_days = close_index - index if close_index is not None else None
            path = values[index : (close_index + 1 if close_index is not None else end)]
            adverse = float(np.min((abs(value) - np.abs(path)) / abs(value))) if value != 0 else 0.0
            net_return = (
                float(abs(value) - abs(values[close_index]))
                if close_index is not None
                else float(abs(value) - abs(path[-1]))
            )
            episode_rows.append(
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "security_code": str(code),
                    "episode_start": dates[index],
                    "episode_end": dates[close_index]
                    if close_index is not None
                    else dates[min(end - 1, len(dates) - 1)],
                    "initial_premium_discount": float(value),
                    "closure_day": closure_days,
                    "closed_d1": bool(closure_days is not None and closure_days <= 1),
                    "closed_d3": bool(closure_days is not None and closure_days <= 3),
                    "closed_d5": bool(closure_days is not None and closure_days <= 5),
                    "net_episode_return": net_return,
                    "adverse_excursion": adverse,
                    "evidence_status": "ok",
                }
            )
    if not episode_rows:
        return pd.DataFrame(
            [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "episode_count": 0,
                    "closure_rate_d5": 0.0,
                    "median_closure_days": np.nan,
                    "adverse_excursion_p95": np.nan,
                    "mean_net_episode_return": np.nan,
                    "evidence_status": "insufficient_sample",
                }
            ]
        )
    result = pd.DataFrame(episode_rows)
    result["episode_count"] = len(result)
    result["closure_rate_d5"] = result["closed_d5"].mean()
    result["median_closure_days"] = (
        result["closure_day"].dropna().median() if result["closure_day"].notna().any() else np.nan
    )
    result["adverse_excursion_p95"] = result["adverse_excursion"].quantile(0.05)
    result["mean_net_episode_return"] = result["net_episode_return"].mean()
    return result


def cross_border_stale_board(
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    underlying_calendar: pd.DataFrame | None,
    *,
    date_column: str = "trade_date",
    code_column: str = "security_code",
    max_stale_days: int = 1,
) -> pd.DataFrame:
    """Measure stale-underlying exposure for cross-border ETFs.

    The upstream calendar must explicitly provide ``market_open``.  Missing
    calendars produce ``data_missing`` rather than treating every day as open.
    """
    required_instrument = {code_column, "cross_border"}
    required_price = {code_column, date_column, "close"}
    if not required_instrument.issubset(instruments.columns) or not required_price.issubset(
        prices.columns
    ):
        return pd.DataFrame(
            [
                {
                    "security_code": "",
                    "stale_ratio": np.nan,
                    "max_stale_days": np.nan,
                    "evidence_status": "data_missing",
                }
            ]
        )
    cb_mask = _parse_bool_series(instruments["cross_border"])
    cross_codes = set(instruments.loc[cb_mask, code_column].astype(str))
    if not cross_codes:
        return pd.DataFrame(
            [
                {
                    "security_code": "",
                    "stale_ratio": 0.0,
                    "max_stale_days": 0,
                    "evidence_status": "not_applicable",
                }
            ]
        )
    if (
        underlying_calendar is None
        or underlying_calendar.empty
        or not {date_column, "market_open"}.issubset(underlying_calendar.columns)
    ):
        return pd.DataFrame(
            [
                {
                    "security_code": "",
                    "stale_ratio": np.nan,
                    "max_stale_days": np.nan,
                    "evidence_status": "data_missing",
                }
            ]
        )
    frame = prices[prices[code_column].astype(str).isin(cross_codes)].copy()
    frame[date_column] = _normalize_trade_date(frame[date_column])
    calendar = underlying_calendar[[date_column, "market_open"]].copy()
    calendar[date_column] = _normalize_trade_date(calendar[date_column])
    frame = frame.merge(calendar, on=date_column, how="left", validate="many_to_one")
    if frame["market_open"].isna().any():
        status = "data_missing"
    else:
        status = "ok"
    rows = []
    for code, group in frame.groupby(code_column):
        closes = pd.to_numeric(group["close"], errors="coerce")
        unchanged = closes.diff().abs().fillna(0.0).le(1e-12)
        market_open = _parse_bool_series(group["market_open"])
        stale = unchanged & (~market_open)
        stale_runs = stale.astype(int).groupby((~stale).cumsum()).sum()
        maximum_stale = int(stale_runs.max() or 0)
        rows.append(
            {
                "security_code": str(code),
                "stale_ratio": float(stale.mean()) if len(group) else np.nan,
                "max_stale_days": maximum_stale,
                "evidence_status": status,
                "stale_threshold_status": ("failed" if maximum_stale > max_stale_days else "ok"),
            }
        )
    return pd.DataFrame(rows)


def capacity_board(
    execution: pd.DataFrame,
    *,
    min_fill_ratio: float = 0.30,
) -> pd.DataFrame:
    """Report requested/fill/capacity metrics and hard capacity status."""
    required = {"strategy_id", "strategy_version", "requested_notional", "filled_notional"}
    if execution.empty or not required.issubset(execution.columns):
        return pd.DataFrame(
            [
                {
                    "strategy_id": "",
                    "strategy_version": "",
                    "requested_notional": 0.0,
                    "filled_notional": 0.0,
                    "fill_ratio": np.nan,
                    "capacity_status": "data_missing",
                    "evidence_status": "data_missing",
                }
            ]
        )
    groups = execution.groupby(["strategy_id", "strategy_version"], dropna=False)
    rows = []
    for (strategy_id, version), group in groups:
        requested = float(pd.to_numeric(group["requested_notional"], errors="coerce").abs().sum())
        filled = float(pd.to_numeric(group["filled_notional"], errors="coerce").abs().sum())
        ratio = filled / requested if requested else 1.0
        rows.append(
            {
                "strategy_id": str(strategy_id),
                "strategy_version": str(version),
                "requested_notional": requested,
                "filled_notional": filled,
                "fill_ratio": ratio,
                "notional_fill_ratio": ratio,
                "capacity_status": "ok" if ratio >= min_fill_ratio else "failed",
                "evidence_status": "ok",
            }
        )
    return pd.DataFrame(rows)


def gate_review_board(
    intents: pd.DataFrame,
    *,
    gate_state_column: str = "gate_state",
) -> pd.DataFrame:
    """Summarize gate states and realized exposure multipliers."""
    required = {"strategy_id", "strategy_version", gate_state_column, "exposure_multiplier"}
    if intents.empty or not required.issubset(intents.columns):
        return pd.DataFrame([{"evidence_status": "data_missing", "gate_count": 0}])
    group_cols = ["strategy_id", "strategy_version", gate_state_column]
    return (
        intents.groupby(group_cols, dropna=False)
        .agg(
            gate_count=(gate_state_column, "size"),
            mean_exposure_multiplier=("exposure_multiplier", "mean"),
            min_exposure_multiplier=("exposure_multiplier", "min"),
        )
        .reset_index()
        .assign(evidence_status="ok")
    )


def regime_review_board(
    daily: pd.DataFrame,
    regime: pd.DataFrame | None,
    *,
    regime_column: str = "regime",
) -> pd.DataFrame:
    """Evaluate strategy returns by an externally frozen market regime table."""
    if regime is None or regime.empty or daily.empty:
        return pd.DataFrame([{"regime": "", "observations": 0, "evidence_status": "data_missing"}])
    if "trade_date" not in daily or "trade_date" not in regime or regime_column not in regime:
        return pd.DataFrame([{"regime": "", "observations": 0, "evidence_status": "data_missing"}])
    left = daily[["trade_date", "net_return"]].copy()
    right = regime[["trade_date", regime_column]].copy()
    left["trade_date"] = _normalize_trade_date(left["trade_date"])
    right["trade_date"] = _normalize_trade_date(right["trade_date"])
    left = left.dropna(subset=["trade_date"])
    right = right.dropna(subset=["trade_date"])
    joined = left.merge(right, on="trade_date", how="inner", validate="many_to_one")
    if joined.empty:
        return pd.DataFrame([{"regime": "", "observations": 0, "evidence_status": "data_missing"}])
    return (
        joined.groupby(regime_column, dropna=False)
        .agg(
            observations=("net_return", "size"),
            mean_return=("net_return", "mean"),
            cumulative_return=("net_return", lambda values: float((1 + values).prod() - 1)),
        )
        .reset_index()
        .rename(columns={regime_column: "regime"})
        .assign(evidence_status="ok")
    )


def trial_census_board(
    card: Any,
    *,
    observations: pd.DataFrame | None = None,
    trial_matrix: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Record explicit trial-census and overfitting evidence."""
    evidence = card.raw.get("evidence", {})
    status = str(evidence.get("trial_census_status", "missing"))
    trial_count = evidence.get("trial_count_total", 0)
    obs_count = len(observations) if observations is not None and not observations.empty else None
    explicit = trial_census(trial_matrix, observations=obs_count)
    if trial_matrix is not None and not trial_matrix.empty:
        status = str(explicit["trial_census_status"])
        trial_count = int(explicit["trial_count_total"])
    return pd.DataFrame(
        [
            {
                "strategy_id": card.strategy_id,
                "strategy_version": card.version,
                "experiment_family": evidence.get("experiment_family", ""),
                "trial_census_status": status,
                "trial_count_total": trial_count,
                "dsr_status": explicit.get("dsr_status", evidence.get("dsr_status", "UNAVAILABLE")),
                "pbo_status": explicit.get("pbo_status", evidence.get("pbo_status", "UNAVAILABLE")),
                "fdr_status": explicit.get("fdr_status", evidence.get("fdr_status", "UNAVAILABLE")),
                "evidence_status": (
                    explicit.get("evidence_status", "ok")
                    if trial_matrix is not None and not trial_matrix.empty
                    else ("ok" if status in {"populated", "complete"} else "data_missing")
                ),
            }
        ]
    )
