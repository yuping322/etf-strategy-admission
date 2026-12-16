"""Deterministic ETF portfolio overlap and marginal diagnostics."""

from __future__ import annotations

import pandas as pd

from .metrics import max_drawdown


def _normalize_trade_date(values: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(values, errors="coerce")
    if isinstance(parsed.dtype, pd.DatetimeTZDtype):
        parsed = parsed.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    return parsed.dt.normalize()


def weight_overlap(
    left: pd.DataFrame,
    right: pd.DataFrame,
    *,
    key: str = "security_code",
) -> float:
    """Return the latest minimum-weight overlap on one ETF/index/sleeve key."""
    if left.empty or right.empty or key not in left or key not in right:
        return 0.0
    left_latest = left[left["trade_date"].eq(left["trade_date"].max())]
    right_latest = right[right["trade_date"].eq(right["trade_date"].max())]
    left_weights = left_latest.groupby(key)["actual_weight"].sum()
    right_weights = right_latest.groupby(key)["actual_weight"].sum()
    return float(pd.concat([left_weights, right_weights], axis=1).fillna(0.0).min(axis=1).sum())


def pnl_overlap(left: pd.DataFrame, right: pd.DataFrame) -> dict[str, object]:
    """Measure return correlation and same-crash-day ratio for two ledgers."""
    if left.empty or right.empty:
        return {"pnl_corr": 0.0, "same_crash_day_ratio": 0.0, "evidence_status": "data_missing"}
    left_df = left[["trade_date", "net_return"]].copy()
    right_df = right[["trade_date", "net_return"]].copy()
    left_df["trade_date"] = _normalize_trade_date(left_df["trade_date"])
    right_df["trade_date"] = _normalize_trade_date(right_df["trade_date"])
    left_df = left_df.dropna(subset=["trade_date"])
    right_df = right_df.dropna(subset=["trade_date"])
    joined = left_df.merge(
        right_df,
        on="trade_date",
        suffixes=("_left", "_right"),
        validate="one_to_one",
    )
    if len(joined) < 2:
        return {
            "pnl_corr": 0.0,
            "same_crash_day_ratio": 0.0,
            "evidence_status": "insufficient_sample",
        }
    left_std = float(joined["net_return_left"].std(ddof=1))
    right_std = float(joined["net_return_right"].std(ddof=1))
    if left_std == 0.0 or right_std == 0.0:
        corr = float("nan")
    else:
        corr = float(joined["net_return_left"].corr(joined["net_return_right"]))
    crash = (joined["net_return_left"] < 0) & (joined["net_return_right"] < 0)
    return {
        "pnl_corr": 0.0 if pd.isna(corr) else corr,
        "same_crash_day_ratio": float(crash.mean()),
        "evidence_status": "ok",
    }


def combo_marginal(
    base_daily: pd.DataFrame,
    candidate_daily: pd.DataFrame,
    *,
    candidate_weight: float = 0.10,
) -> dict[str, object]:
    """Compare a candidate at its configured marginal weight against a base ledger."""
    if not 0.0 < candidate_weight <= 1.0:
        raise ValueError("candidate_weight must be in (0,1]")
    if base_daily.empty or candidate_daily.empty:
        return {"delta_sharpe": 0.0, "delta_max_drawdown": 0.0, "evidence_status": "data_missing"}
    base_df = base_daily[["trade_date", "net_return"]].copy()
    cand_df = candidate_daily[["trade_date", "net_return"]].copy()
    base_df["trade_date"] = _normalize_trade_date(base_df["trade_date"])
    cand_df["trade_date"] = _normalize_trade_date(cand_df["trade_date"])
    base_df = base_df.dropna(subset=["trade_date"])
    cand_df = cand_df.dropna(subset=["trade_date"])
    joined = base_df.merge(
        cand_df,
        on="trade_date",
        suffixes=("_base", "_candidate"),
        validate="one_to_one",
    )
    if joined.empty:
        return {"delta_sharpe": 0.0, "delta_max_drawdown": 0.0, "evidence_status": "data_missing"}
    base = joined["net_return_base"]
    combo = (1.0 - candidate_weight) * base + candidate_weight * joined["net_return_candidate"]
    base_sharpe = _sharpe(base)
    combo_sharpe = _sharpe(combo)
    base_dd = _drawdown(base)
    combo_dd = _drawdown(combo)
    return {
        "delta_sharpe": combo_sharpe - base_sharpe,
        "delta_max_drawdown": combo_dd - base_dd,
        "candidate_weight": candidate_weight,
        "evidence_status": "ok",
    }


def combo_marginal_grid(
    base_daily: pd.DataFrame,
    candidate_daily: pd.DataFrame,
    *,
    candidate_weights: tuple[float, ...] = (0.05, 0.10, 0.20),
    strategy_id: str = "",
    strategy_version: str = "",
) -> pd.DataFrame:
    """Evaluate fixed 5/10/20% candidate weights; 10% is the primary row."""
    rows = []
    for weight in candidate_weights:
        rows.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                **combo_marginal(base_daily, candidate_daily, candidate_weight=weight),
                "is_primary_weight": weight == 0.10,
            }
        )
    return pd.DataFrame(rows)


def _sharpe(returns: pd.Series) -> float:
    volatility = float(returns.std(ddof=1))
    return float(returns.mean() / volatility * 252**0.5) if volatility > 0 else 0.0


def _drawdown(returns: pd.Series) -> float:
    nav = (1.0 + returns.fillna(0.0)).cumprod()
    return max_drawdown(nav)
