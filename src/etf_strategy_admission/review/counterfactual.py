"""Gate G4 counterfactual stress tests: low-rate haircut, rate-spike shock, and LOAO attribution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..core.metrics import TRADING_DAYS_PER_YEAR
from .metrics import metrics
from .portfolio import _normalize_trade_date

_LONG_BOND_BUCKET = "CN_LONG_BOND"
_CASH_SHORT_BOND_BUCKET = "CN_CASH_SHORT_BOND"


@dataclass(frozen=True)
class CounterfactualConfig:
    """Configuration thresholds and shock parameters for Gate G4."""

    bond_drift_haircut_bps_base: float = -200.0
    bond_drift_haircut_bps_severe: float = -300.0
    cash_drift_haircut_bps: float = -100.0
    rate_spike_bps: float = 80.0
    rate_spike_duration_days: int = 60
    default_long_bond_duration: float = 7.5
    min_sharpe_after_base_haircut: float = 0.50
    min_cagr_after_base_haircut: float = 0.015
    loao_buckets: tuple[str, ...] = ("GOLD", "US_CROSS_BORDER", "CN_LONG_BOND")
    loao_max_sharpe_drop_ratio: float = 0.50
    loao_min_oos_sharpe: float = 0.30
    annualization_days: int = TRADING_DAYS_PER_YEAR


def _to_float(value: object) -> float:
    if isinstance(value, (bool, np.bool_)):
        return float(int(value))
    if isinstance(value, (int, float, np.integer, np.floating)):
        return float(value)
    return float(str(value))


def _resolve_column(frame: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
    for name in candidates:
        if name in frame.columns:
            return name
    return None


def _normalize_date_index_series(index: pd.Index) -> pd.Series:
    return _normalize_trade_date(pd.Series(index, index=index))


def _normalize_daily_returns(daily_returns: pd.DataFrame) -> pd.DataFrame:
    if daily_returns.empty or "net_return" not in daily_returns.columns:
        return pd.DataFrame(columns=["trade_date", "net_return"])
    frame = daily_returns.copy()
    if "trade_date" in frame.columns:
        frame["trade_date"] = _normalize_trade_date(frame["trade_date"])
    elif isinstance(frame.index, pd.DatetimeIndex):
        frame["trade_date"] = _normalize_date_index_series(frame.index).to_numpy()
    else:
        raise ValueError("daily_returns must contain a 'trade_date' column or DatetimeIndex.")
    frame["net_return"] = pd.to_numeric(frame["net_return"], errors="coerce").fillna(0.0)
    frame = (
        frame.dropna(subset=["trade_date"])
        .drop_duplicates(subset=["trade_date"], keep="last")
        .sort_values("trade_date")
        .reset_index(drop=True)
    )
    return frame


def _has_nonfinite_asset_returns(asset_returns: pd.DataFrame) -> bool:
    if asset_returns.empty:
        return False
    code_col = _resolve_column(asset_returns, ("security_code", "code", "asset_code", "ticker"))
    ret_col = _resolve_column(asset_returns, ("return", "net_return", "daily_return", "ret"))
    date_col = _resolve_column(asset_returns, ("trade_date", "date"))
    if code_col is not None and ret_col is not None and date_col is not None:
        arr = pd.to_numeric(asset_returns[ret_col], errors="coerce").to_numpy(dtype=float)
        return bool(np.isinf(arr).any())
    for col in asset_returns.columns:
        if col == date_col:
            continue
        arr = pd.to_numeric(asset_returns[col], errors="coerce").to_numpy(dtype=float)
        if np.isinf(arr).any():
            return True
    return False


def _align_bucket_weights(
    trade_dates: pd.Series,
    bucket_weights: pd.DataFrame,
) -> pd.DataFrame:
    aligned = pd.DataFrame({"trade_date": trade_dates.reset_index(drop=True)})
    if bucket_weights.empty:
        return aligned.set_index("trade_date")
    weights = bucket_weights.copy()
    if "trade_date" in weights.columns:
        weights["trade_date"] = _normalize_trade_date(weights["trade_date"])
        weights = weights.dropna(subset=["trade_date"]).groupby("trade_date", as_index=True).sum()
    elif isinstance(weights.index, pd.DatetimeIndex):
        weights.index = pd.DatetimeIndex(_normalize_date_index_series(weights.index))
        weights.index.name = "trade_date"
        weights = weights.loc[weights.index.notna()].groupby(level=0).sum()
    else:
        raise ValueError("bucket_weights must contain a 'trade_date' column or DatetimeIndex.")
    weights = (
        weights.apply(pd.to_numeric, errors="coerce").replace([np.inf, -np.inf], np.nan).fillna(0.0)
    )
    return weights.reindex(aligned["trade_date"]).fillna(0.0)


def _compute_bucket_weights_from_holdings(
    holdings: pd.DataFrame,
    bucket_map: dict[str, str],
    trade_dates: pd.Series,
) -> pd.DataFrame:
    empty = pd.DataFrame(index=pd.Index(trade_dates, name="trade_date"))
    if holdings.empty or not bucket_map:
        return empty
    code_col = _resolve_column(holdings, ("security_code", "code", "asset_code", "ticker"))
    weight_col = _resolve_column(holdings, ("actual_weight", "weight"))
    date_col = _resolve_column(holdings, ("trade_date", "date"))
    if code_col is None or weight_col is None or date_col is None:
        return empty

    frame = holdings[[date_col, code_col, weight_col]].copy()
    frame["trade_date"] = _normalize_trade_date(frame[date_col])
    frame["security_code"] = frame[code_col].astype(str)
    frame["weight"] = (
        pd.to_numeric(frame[weight_col], errors="coerce")
        .replace([np.inf, -np.inf], np.nan)
        .fillna(0.0)
    )
    frame["bucket"] = frame["security_code"].map(lambda code: str(bucket_map.get(code, "")))
    frame = frame.dropna(subset=["trade_date"])
    frame = frame[frame["bucket"].ne("")]
    if frame.empty:
        return empty

    pivot = frame.pivot_table(
        index="trade_date",
        columns="bucket",
        values="weight",
        aggfunc="sum",
        fill_value=0.0,
    ).sort_index()
    return pivot.reindex(pd.Index(trade_dates, name="trade_date")).fillna(0.0)


def _normalize_asset_returns_wide(
    asset_returns: pd.DataFrame,
    trade_dates: pd.Series,
) -> pd.DataFrame:
    empty = pd.DataFrame(index=pd.Index(trade_dates, name="trade_date"))
    if asset_returns.empty:
        return empty

    code_col = _resolve_column(asset_returns, ("security_code", "code", "asset_code", "ticker"))
    ret_col = _resolve_column(asset_returns, ("return", "net_return", "daily_return", "ret"))
    date_col = _resolve_column(asset_returns, ("trade_date", "date"))

    if code_col is not None and ret_col is not None and date_col is not None:
        long_df = asset_returns[[date_col, code_col, ret_col]].copy()
        long_df["trade_date"] = _normalize_trade_date(long_df[date_col])
        long_df["security_code"] = long_df[code_col].astype(str)
        long_df["ret"] = pd.to_numeric(long_df[ret_col], errors="coerce")
        long_df = long_df.dropna(subset=["trade_date"])
        wide = long_df.pivot_table(
            index="trade_date",
            columns="security_code",
            values="ret",
            aggfunc="last",
        )
    else:
        wide = asset_returns.copy()
        if date_col is not None:
            wide[date_col] = _normalize_trade_date(wide[date_col])
            wide = wide.dropna(subset=[date_col]).set_index(date_col)
        elif isinstance(wide.index, pd.DatetimeIndex):
            wide.index = pd.DatetimeIndex(_normalize_date_index_series(wide.index))
            wide = wide.loc[wide.index.notna()]
        else:
            return empty
        wide.columns = [str(col) for col in wide.columns]
        wide = wide.apply(pd.to_numeric, errors="coerce")
        wide = wide.groupby(level=0).last()

    wide.index.name = "trade_date"
    return wide.reindex(pd.Index(trade_dates, name="trade_date"))


def _best_calendar_year(frame: pd.DataFrame) -> int | None:
    if frame.empty:
        return None
    years = frame["trade_date"].dt.year
    annual_returns = frame.groupby(years)["net_return"].apply(
        lambda s: float((1.0 + s.to_numpy(dtype=float)).prod() - 1.0)
    )
    if annual_returns.empty:
        return None
    return int(annual_returns.idxmax())


def _safe_drop_ratio(base_sharpe: float, stressed_sharpe: float) -> float:
    if not np.isfinite(base_sharpe) or base_sharpe <= 0.0:
        return 0.0
    return float((base_sharpe - stressed_sharpe) / base_sharpe)


def apply_low_rate_haircut(
    daily_returns: pd.DataFrame,
    bucket_weights: pd.DataFrame,
    *,
    bond_haircut_bps: float = -200.0,
    cash_haircut_bps: float = -100.0,
    inject_rate_spike: bool = True,
    rate_spike_bps: float = 80.0,
    rate_spike_days: int = 60,
    bond_duration: float = 7.5,
    annualization_days: int = TRADING_DAYS_PER_YEAR,
) -> pd.DataFrame:
    """Apply low-rate carry haircut and optional synthetic rate-spike shock."""
    frame = _normalize_daily_returns(daily_returns)
    if frame.empty:
        return frame

    if annualization_days <= 0:
        raise ValueError("annualization_days must be positive.")

    aligned_weights = _align_bucket_weights(frame["trade_date"], bucket_weights)
    w_long_bond = (
        np.maximum(aligned_weights[_LONG_BOND_BUCKET].to_numpy(dtype=float), 0.0)
        if _LONG_BOND_BUCKET in aligned_weights.columns
        else np.zeros(len(frame), dtype=float)
    )
    w_cash_short = (
        np.maximum(aligned_weights[_CASH_SHORT_BOND_BUCKET].to_numpy(dtype=float), 0.0)
        if _CASH_SHORT_BOND_BUCKET in aligned_weights.columns
        else np.zeros(len(frame), dtype=float)
    )

    bond_daily_drag = float(bond_haircut_bps) / 10000.0 / float(annualization_days)
    cash_daily_drag = float(cash_haircut_bps) / 10000.0 / float(annualization_days)
    drift_adj = w_long_bond * bond_daily_drag + w_cash_short * cash_daily_drag

    spike_adj = np.zeros(len(frame), dtype=float)
    best_year: int | None = None
    if (
        inject_rate_spike
        and rate_spike_days > 0
        and rate_spike_bps != 0.0
        and np.any(w_long_bond > 0.0)
    ):
        best_year = _best_calendar_year(frame)
        if best_year is not None:
            year_positions = np.flatnonzero(frame["trade_date"].dt.year.to_numpy() == best_year)
            shock_positions = year_positions[: int(rate_spike_days)]
            if len(shock_positions) > 0:
                daily_spike_return = (
                    -float(bond_duration)
                    * (float(rate_spike_bps) / 10000.0)
                    / float(len(shock_positions))
                )
                spike_adj[shock_positions] = daily_spike_return * w_long_bond[shock_positions]

    out = frame.copy()
    out["haircut_drift_adj"] = drift_adj
    out["rate_spike_adj"] = spike_adj
    out["net_return"] = out["net_return"].to_numpy(dtype=float) + drift_adj + spike_adj
    out.attrs["rate_spike_year"] = best_year
    return out


def compute_loao_attribution(
    daily_returns: pd.DataFrame,
    holdings: pd.DataFrame,
    asset_returns: pd.DataFrame,
    bucket_map: dict[str, str],
    *,
    cash_return_daily: float = 0.015 / TRADING_DAYS_PER_YEAR,
    buckets: tuple[str, ...] = ("GOLD", "US_CROSS_BORDER", "CN_LONG_BOND"),
    oos_years: int = 5,
    annualization_days: int = TRADING_DAYS_PER_YEAR,
) -> dict[str, dict[str, object]]:
    """Replace each target bucket's return contribution with cash return (LOAO)."""
    if annualization_days <= 0:
        raise ValueError("annualization_days must be positive.")
    daily = _normalize_daily_returns(daily_returns)
    if daily.empty:
        return {
            bucket: {
                "bucket": bucket,
                "status": "MISSING_DATA",
                "avg_weight": 0.0,
                "max_weight": 0.0,
                "active_days": 0,
                "base_full_sharpe": 0.0,
                "stressed_full_sharpe": 0.0,
                "sharpe_drop": 0.0,
                "sharpe_drop_ratio": 0.0,
                "base_oos_sharpe": 0.0,
                "stressed_oos_sharpe": 0.0,
                "oos_sharpe_drop_ratio": 0.0,
                "base_full_cagr": 0.0,
                "stressed_full_cagr": 0.0,
                "base_oos_cagr": 0.0,
                "stressed_oos_cagr": 0.0,
                "cash_return_daily": float(cash_return_daily),
                "oos_years": int(oos_years),
            }
            for bucket in buckets
        }

    trade_dates = daily["trade_date"]
    max_year = int(trade_dates.dt.year.max())
    oos_start_year = max_year - max(int(oos_years), 1) + 1
    oos_mask = trade_dates.dt.year.ge(oos_start_year).to_numpy()

    base_full = metrics(daily, periods_per_year=annualization_days)
    base_oos = metrics(daily.loc[oos_mask], periods_per_year=annualization_days)

    code_col = _resolve_column(holdings, ("security_code", "code", "asset_code", "ticker"))
    weight_col = _resolve_column(holdings, ("actual_weight", "weight"))
    date_col = _resolve_column(holdings, ("trade_date", "date"))

    has_holdings = (
        not holdings.empty
        and code_col is not None
        and weight_col is not None
        and date_col is not None
    )
    wide_returns = _normalize_asset_returns_wide(asset_returns, trade_dates)

    if has_holdings:
        h = holdings[[date_col, code_col, weight_col]].copy()
        h["trade_date"] = _normalize_trade_date(h[date_col])
        h["security_code"] = h[code_col].astype(str)
        h["weight"] = (
            pd.to_numeric(h[weight_col], errors="coerce")
            .replace([np.inf, -np.inf], np.nan)
            .fillna(0.0)
        )
        h = h.dropna(subset=["trade_date"])
        wide_weights = (
            h.pivot_table(
                index="trade_date",
                columns="security_code",
                values="weight",
                aggfunc="sum",
                fill_value=0.0,
            )
            .reindex(pd.Index(trade_dates, name="trade_date"))
            .fillna(0.0)
        )
    else:
        wide_weights = pd.DataFrame(index=pd.Index(trade_dates, name="trade_date"))

    base_returns_arr = daily["net_return"].to_numpy(dtype=float)
    results: dict[str, dict[str, object]] = {}

    for bucket in buckets:
        bucket_codes = sorted(
            code for code, mapped in bucket_map.items() if str(mapped) == str(bucket)
        )
        held_codes = [code for code in bucket_codes if code in wide_weights.columns]

        if not has_holdings or wide_returns.empty:
            results[bucket] = {
                "bucket": bucket,
                "status": "MISSING_DATA",
                "avg_weight": 0.0,
                "max_weight": 0.0,
                "active_days": 0,
                "base_full_sharpe": base_full["sharpe"],
                "stressed_full_sharpe": base_full["sharpe"],
                "sharpe_drop": 0.0,
                "sharpe_drop_ratio": 0.0,
                "base_oos_sharpe": base_oos["sharpe"],
                "stressed_oos_sharpe": base_oos["sharpe"],
                "oos_sharpe_drop_ratio": 0.0,
                "base_full_cagr": base_full["annual_return"],
                "stressed_full_cagr": base_full["annual_return"],
                "base_oos_cagr": base_oos["annual_return"],
                "stressed_oos_cagr": base_oos["annual_return"],
                "cash_return_daily": float(cash_return_daily),
                "oos_years": int(oos_years),
            }
            continue

        if not held_codes:
            results[bucket] = {
                "bucket": bucket,
                "status": "NOT_HELD",
                "avg_weight": 0.0,
                "max_weight": 0.0,
                "active_days": 0,
                "base_full_sharpe": base_full["sharpe"],
                "stressed_full_sharpe": base_full["sharpe"],
                "sharpe_drop": 0.0,
                "sharpe_drop_ratio": 0.0,
                "base_oos_sharpe": base_oos["sharpe"],
                "stressed_oos_sharpe": base_oos["sharpe"],
                "oos_sharpe_drop_ratio": 0.0,
                "base_full_cagr": base_full["annual_return"],
                "stressed_full_cagr": base_full["annual_return"],
                "base_oos_cagr": base_oos["annual_return"],
                "stressed_oos_cagr": base_oos["annual_return"],
                "cash_return_daily": float(cash_return_daily),
                "oos_years": int(oos_years),
            }
            continue

        bucket_w = np.zeros(len(daily), dtype=float)
        bucket_contrib = np.zeros(len(daily), dtype=float)
        missing_codes: list[str] = []
        for code in held_codes:
            w_arr = wide_weights[code].to_numpy(dtype=float)
            active_mask = np.abs(w_arr) > 1e-12
            if not np.any(active_mask):
                continue
            bucket_w += w_arr
            if code not in wide_returns.columns:
                missing_codes.append(code)
                continue
            r_raw = wide_returns[code].to_numpy(dtype=float)
            if not np.any(np.isfinite(r_raw[active_mask])):
                missing_codes.append(code)
                continue
            r_arr = np.where(np.isfinite(r_raw), r_raw, 0.0)
            bucket_contrib += w_arr * r_arr

        active_days = int(np.sum(np.abs(bucket_w) > 1e-12))
        if missing_codes:
            results[bucket] = {
                "bucket": bucket,
                "status": "MISSING_ASSET_RETURNS",
                "missing_assets": missing_codes,
                "avg_weight": float(np.mean(bucket_w)),
                "max_weight": float(np.max(bucket_w)),
                "active_days": active_days,
                "base_full_sharpe": base_full["sharpe"],
                "stressed_full_sharpe": base_full["sharpe"],
                "sharpe_drop": 0.0,
                "sharpe_drop_ratio": 0.0,
                "base_oos_sharpe": base_oos["sharpe"],
                "stressed_oos_sharpe": base_oos["sharpe"],
                "oos_sharpe_drop_ratio": 0.0,
                "base_full_cagr": base_full["annual_return"],
                "stressed_full_cagr": base_full["annual_return"],
                "base_oos_cagr": base_oos["annual_return"],
                "stressed_oos_cagr": base_oos["annual_return"],
                "cash_return_daily": float(cash_return_daily),
                "oos_years": int(oos_years),
            }
            continue

        stressed_arr = base_returns_arr - bucket_contrib + bucket_w * float(cash_return_daily)
        stressed_df = pd.DataFrame({"trade_date": trade_dates, "net_return": stressed_arr})

        stressed_full = metrics(stressed_df, periods_per_year=annualization_days)
        stressed_oos = metrics(stressed_df.loc[oos_mask], periods_per_year=annualization_days)

        sharpe_drop = float(base_full["sharpe"] - stressed_full["sharpe"])
        results[bucket] = {
            "bucket": bucket,
            "status": "EVALUATED" if active_days > 0 else "NOT_HELD",
            "avg_weight": float(np.mean(bucket_w)),
            "max_weight": float(np.max(bucket_w)),
            "active_days": active_days,
            "base_full_sharpe": base_full["sharpe"],
            "stressed_full_sharpe": stressed_full["sharpe"],
            "sharpe_drop": sharpe_drop,
            "sharpe_drop_ratio": _safe_drop_ratio(base_full["sharpe"], stressed_full["sharpe"]),
            "base_oos_sharpe": base_oos["sharpe"],
            "stressed_oos_sharpe": stressed_oos["sharpe"],
            "oos_sharpe_drop_ratio": _safe_drop_ratio(base_oos["sharpe"], stressed_oos["sharpe"]),
            "base_full_cagr": base_full["annual_return"],
            "stressed_full_cagr": stressed_full["annual_return"],
            "base_oos_cagr": base_oos["annual_return"],
            "stressed_oos_cagr": stressed_oos["annual_return"],
            "cash_return_daily": float(cash_return_daily),
            "oos_years": int(oos_years),
        }

    return results


def evaluate_g4_counterfactual(
    daily_returns: pd.DataFrame,
    holdings: pd.DataFrame,
    asset_returns: pd.DataFrame | None,
    bucket_map: dict[str, str],
    *,
    is_single_asset_satellite: bool = False,
    config: CounterfactualConfig | None = None,
) -> dict[str, object]:
    """Evaluate Gate G4 counterfactual stress (G4a low-rate/shock + G4b LOAO)."""
    cfg = config if config is not None else CounterfactualConfig()
    daily = _normalize_daily_returns(daily_returns)

    if daily.empty:
        return {
            "gate": "G4_COUNTERFACTUAL_STRESS",
            "status": "WATCH",
            "flags": ["DATA_MISSING"],
            "metrics": {},
            "low_rate": {"status": "DATA_MISSING"},
            "loao": {"status": "DATA_MISSING", "buckets": {}},
        }

    if not np.isfinite(daily["net_return"].to_numpy(dtype=float)).all() or (
        asset_returns is not None and _has_nonfinite_asset_returns(asset_returns)
    ):
        return {
            "gate": "G4_COUNTERFACTUAL_STRESS",
            "status": "BLOCKED",
            "flags": ["INVALID_RETURNS"],
            "metrics": {},
            "low_rate": {"status": "BLOCKED"},
            "loao": {"status": "BLOCKED", "buckets": {}},
        }

    base_metrics = metrics(daily, periods_per_year=cfg.annualization_days)
    holdings_missing = holdings.empty
    bucket_weights = _compute_bucket_weights_from_holdings(
        holdings,
        bucket_map,
        daily["trade_date"],
    )

    base_stressed = apply_low_rate_haircut(
        daily,
        bucket_weights,
        bond_haircut_bps=cfg.bond_drift_haircut_bps_base,
        cash_haircut_bps=cfg.cash_drift_haircut_bps,
        inject_rate_spike=False,
        rate_spike_bps=cfg.rate_spike_bps,
        rate_spike_days=cfg.rate_spike_duration_days,
        bond_duration=cfg.default_long_bond_duration,
        annualization_days=cfg.annualization_days,
    )
    base_stressed_metrics = metrics(base_stressed, periods_per_year=cfg.annualization_days)

    severe_stressed = apply_low_rate_haircut(
        daily,
        bucket_weights,
        bond_haircut_bps=cfg.bond_drift_haircut_bps_severe,
        cash_haircut_bps=cfg.cash_drift_haircut_bps,
        inject_rate_spike=True,
        rate_spike_bps=cfg.rate_spike_bps,
        rate_spike_days=cfg.rate_spike_duration_days,
        bond_duration=cfg.default_long_bond_duration,
        annualization_days=cfg.annualization_days,
    )
    severe_stressed_metrics = metrics(severe_stressed, periods_per_year=cfg.annualization_days)

    flags: list[str] = []
    if holdings_missing:
        flags.append("HOLDINGS_MISSING")
    if (
        base_stressed_metrics["sharpe"] < cfg.min_sharpe_after_base_haircut
        or base_stressed_metrics["annual_return"] < cfg.min_cagr_after_base_haircut
    ):
        flags.append("LOW_RATE_FRAGILE")

    loao_buckets_result: dict[str, dict[str, object]] = {}
    loao_unavailable = False
    loao_asset_returns_missing = False
    dependent_buckets: list[str] = []
    worst_sharpe_drop_ratio = 0.0
    min_stressed_oos_sharpe: float | None = None

    if asset_returns is None or asset_returns.empty:
        loao_unavailable = True
        loao_status = "UNAVAILABLE"
        flags.append("LOAO_UNAVAILABLE")
    else:
        cash_daily = 0.015 / float(cfg.annualization_days)
        loao_buckets_result = compute_loao_attribution(
            daily,
            holdings,
            asset_returns,
            bucket_map,
            cash_return_daily=cash_daily,
            buckets=cfg.loao_buckets,
            annualization_days=cfg.annualization_days,
        )
        for bucket_name, entry in loao_buckets_result.items():
            entry_status = entry.get("status")
            if entry_status == "MISSING_ASSET_RETURNS":
                loao_asset_returns_missing = True
                continue
            if entry_status != "EVALUATED":
                continue
            drop_ratio = _to_float(entry["sharpe_drop_ratio"])
            oos_sharpe = _to_float(entry["stressed_oos_sharpe"])
            worst_sharpe_drop_ratio = max(worst_sharpe_drop_ratio, drop_ratio)
            if min_stressed_oos_sharpe is None or oos_sharpe < min_stressed_oos_sharpe:
                min_stressed_oos_sharpe = oos_sharpe
            if not is_single_asset_satellite and (
                drop_ratio > cfg.loao_max_sharpe_drop_ratio or oos_sharpe < cfg.loao_min_oos_sharpe
            ):
                dependent_buckets.append(bucket_name)

        if loao_asset_returns_missing:
            loao_status = "PARTIAL_MISSING"
            flags.append("LOAO_ASSET_RETURNS_MISSING")
        else:
            loao_status = "EVALUATED"

        if dependent_buckets:
            flags.append("SINGLE_TAILWIND_DEPENDENT")

    if "LOW_RATE_FRAGILE" in flags or "SINGLE_TAILWIND_DEPENDENT" in flags:
        status = "REJECT"
    elif holdings_missing or loao_unavailable or loao_asset_returns_missing:
        status = "WATCH"
    else:
        status = "PASS"

    summary_metrics: dict[str, Any] = {
        "base_sharpe": base_metrics["sharpe"],
        "base_cagr": base_metrics["annual_return"],
        "base_max_drawdown": base_metrics["max_drawdown"],
        "haircut_base_sharpe": base_stressed_metrics["sharpe"],
        "haircut_base_cagr": base_stressed_metrics["annual_return"],
        "haircut_base_max_drawdown": base_stressed_metrics["max_drawdown"],
        "haircut_severe_sharpe": severe_stressed_metrics["sharpe"],
        "haircut_severe_cagr": severe_stressed_metrics["annual_return"],
        "haircut_severe_max_drawdown": severe_stressed_metrics["max_drawdown"],
        "worst_loao_sharpe_drop_ratio": worst_sharpe_drop_ratio,
        "min_loao_stressed_oos_sharpe": (
            min_stressed_oos_sharpe if min_stressed_oos_sharpe is not None else None
        ),
        "is_single_asset_satellite": bool(is_single_asset_satellite),
    }

    return {
        "gate": "G4_COUNTERFACTUAL_STRESS",
        "status": status,
        "flags": flags,
        "metrics": summary_metrics,
        "low_rate": {
            "status": "FRAGILE" if "LOW_RATE_FRAGILE" in flags else "PASS",
            "base": {
                "bond_haircut_bps": cfg.bond_drift_haircut_bps_base,
                "cash_haircut_bps": cfg.cash_drift_haircut_bps,
                "inject_rate_spike": False,
                "metrics": base_stressed_metrics,
            },
            "severe": {
                "bond_haircut_bps": cfg.bond_drift_haircut_bps_severe,
                "cash_haircut_bps": cfg.cash_drift_haircut_bps,
                "inject_rate_spike": True,
                "rate_spike_bps": cfg.rate_spike_bps,
                "rate_spike_duration_days": cfg.rate_spike_duration_days,
                "bond_duration": cfg.default_long_bond_duration,
                "rate_spike_year": severe_stressed.attrs.get("rate_spike_year"),
                "metrics": severe_stressed_metrics,
            },
        },
        "loao": {
            "status": loao_status,
            "exempt_single_asset_satellite": bool(is_single_asset_satellite),
            "dependent_buckets": dependent_buckets,
            "buckets": loao_buckets_result,
        },
    }
