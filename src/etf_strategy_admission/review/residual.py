"""Gate G3: multivariate residual Sharpe, R-squared, and tail-correlation diagnostics."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from ..core.metrics import TRADING_DAYS_PER_YEAR
from .portfolio import _normalize_trade_date, combo_marginal


@dataclass(frozen=True)
class ResidualConfig:
    """Thresholds and estimation parameters for Gate G3 residual orthogonality."""

    residual_sharpe_promote: float = 0.40
    residual_sharpe_reject: float = 0.25
    max_r_squared: float = 0.45
    r_squared_reject: float = 0.60
    tail_quantile: float = 0.10
    tail_corr_promote: float = 0.35
    tail_corr_reject: float = 0.55
    marginal_weight: float = 0.10
    marginal_delta_sharpe_promote: float = 0.05
    marginal_delta_mdd_promote: float = 0.008
    annualization_days: int = TRADING_DAYS_PER_YEAR
    newey_west_lags: int = 5
    oos_years: int = 5


def _empty_ols_stats(columns: list[str], n_obs: int = 0) -> dict[str, object]:
    return {
        "alpha_ann": 0.0,
        "residual_vol_ann": 0.0,
        "residual_sharpe": 0.0,
        "newey_west_t_alpha": 0.0,
        "r_squared": 0.0,
        "betas": {col: 0.0 for col in columns},
        "n_obs": n_obs,
    }


def _solve_ols(design: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Solve OLS with SVD minimum-norm lstsq and small ridge fallback."""
    try:
        coef, *_ = np.linalg.lstsq(design, y, rcond=None)
        if np.all(np.isfinite(coef)):
            return coef
    except np.linalg.LinAlgError:
        pass
    gram = design.T @ design
    ridge = 1e-8 * np.eye(gram.shape[0], dtype=float)
    try:
        return np.linalg.solve(gram + ridge, design.T @ y)
    except np.linalg.LinAlgError:
        return np.linalg.pinv(design) @ y


def _newey_west_se_alpha(
    design: np.ndarray,
    residuals: np.ndarray,
    *,
    lags: int,
) -> float:
    """Compute Bartlett-kernel Newey-West standard error for the intercept term."""
    n_obs = design.shape[0]
    if n_obs < 2:
        return 0.0
    max_lag = max(0, min(int(lags), n_obs - 1))
    scores = design * residuals[:, None]
    meat = scores.T @ scores
    for lag in range(1, max_lag + 1):
        weight = 1.0 - lag / (max_lag + 1.0)
        gamma = scores[lag:].T @ scores[:-lag]
        meat = meat + weight * (gamma + gamma.T)
    gram = design.T @ design
    try:
        bread = np.linalg.pinv(gram)
    except np.linalg.LinAlgError:
        ridge = 1e-8 * np.eye(gram.shape[0], dtype=float)
        bread = np.linalg.pinv(gram + ridge)
    cov = bread @ meat @ bread
    var_alpha = float(cov[0, 0])
    if not np.isfinite(var_alpha) or var_alpha <= 0.0:
        return 0.0
    return float(np.sqrt(var_alpha))


def compute_ols_residual_stats(
    candidate_ret: pd.Series,
    core_returns_df: pd.DataFrame,
    *,
    annualization_days: int = TRADING_DAYS_PER_YEAR,
    newey_west_lags: int = 5,
) -> dict[str, object]:
    """Fit OLS with intercept r_c = alpha + beta^T R_core + eps and report residual stats."""
    if annualization_days <= 0:
        raise ValueError("annualization_days must be positive.")
    columns = [str(col) for col in core_returns_df.columns]
    if candidate_ret.empty:
        return _empty_ols_stats(columns, n_obs=0)

    y_series = pd.to_numeric(candidate_ret, errors="coerce").rename("__candidate__")
    y_series = y_series[~y_series.index.duplicated(keep="last")].sort_index()
    if core_returns_df.empty:
        valid = y_series.replace([np.inf, -np.inf], np.nan).dropna()
        n_obs = int(len(valid))
        if n_obs < 2:
            return _empty_ols_stats(columns, n_obs=n_obs)
        y = valid.to_numpy(dtype=float)
        design = np.ones((n_obs, 1), dtype=float)
        alpha_daily = float(np.mean(y))
        residuals = y - alpha_daily
        res_std = float(np.std(residuals, ddof=1))
        alpha_ann = alpha_daily * annualization_days
        res_vol_ann = res_std * float(np.sqrt(annualization_days))
        res_sharpe = alpha_ann / res_vol_ann if res_vol_ann > 0.0 else 0.0
        se_alpha = _newey_west_se_alpha(design, residuals, lags=newey_west_lags)
        t_alpha = alpha_daily / se_alpha if se_alpha > 0.0 else 0.0
        return {
            "alpha_ann": float(alpha_ann),
            "residual_vol_ann": float(res_vol_ann),
            "residual_sharpe": float(res_sharpe),
            "newey_west_t_alpha": float(t_alpha),
            "r_squared": 0.0,
            "betas": {},
            "n_obs": n_obs,
        }

    x_df = core_returns_df.copy()
    x_df.columns = columns
    x_df = x_df[~x_df.index.duplicated(keep="last")].sort_index()
    x_df = x_df.apply(pd.to_numeric, errors="coerce")
    aligned = pd.concat([y_series, x_df], axis=1, join="inner")
    aligned = aligned.replace([np.inf, -np.inf], np.nan).dropna()
    n_obs = int(len(aligned))
    if n_obs <= len(columns) + 1:
        return _empty_ols_stats(columns, n_obs=n_obs)

    y = aligned["__candidate__"].to_numpy(dtype=float)
    x_mat = aligned[columns].to_numpy(dtype=float)
    design = np.column_stack([np.ones(n_obs, dtype=float), x_mat])

    coef = _solve_ols(design, y)
    residuals = y - design @ coef

    eps_tol = 1e-12
    alpha_daily = float(coef[0])
    raw_alpha_ann = alpha_daily * annualization_days
    alpha_ann = 0.0 if abs(raw_alpha_ann) <= eps_tol else raw_alpha_ann
    res_std = float(np.std(residuals, ddof=1))
    res_vol_ann = res_std * float(np.sqrt(annualization_days))

    ss_res = float(np.sum(residuals**2))
    y_centered = y - float(np.mean(y))
    ss_tot = float(np.sum(y_centered**2))
    if ss_tot > 0.0:
        r_squared = float(np.clip(1.0 - ss_res / ss_tot, 0.0, 1.0))
    else:
        r_squared = 0.0

    if res_vol_ann <= eps_tol or r_squared >= 1.0 - eps_tol:
        res_vol_ann = 0.0
        res_sharpe = 0.0
        t_alpha = 0.0
    else:
        res_sharpe = alpha_ann / res_vol_ann
        se_alpha = _newey_west_se_alpha(design, residuals, lags=newey_west_lags)
        t_alpha = alpha_daily / se_alpha if se_alpha > eps_tol else 0.0
    betas = {col: float(val) for col, val in zip(columns, coef[1:], strict=True)}

    return {
        "alpha_ann": float(alpha_ann),
        "residual_vol_ann": float(res_vol_ann),
        "residual_sharpe": float(res_sharpe),
        "newey_west_t_alpha": float(t_alpha),
        "r_squared": r_squared,
        "betas": betas,
        "n_obs": n_obs,
    }


def compute_tail_correlation(
    candidate_ret: pd.Series,
    core_portfolio_ret: pd.Series,
    *,
    tail_quantile: float = 0.10,
) -> dict[str, object]:
    """Compute correlation and same-down ratio conditioned on core left-tail dates."""
    if not 0.0 < tail_quantile < 1.0:
        raise ValueError("tail_quantile must be strictly between 0 and 1")

    aligned = pd.concat(
        [
            pd.to_numeric(candidate_ret, errors="coerce").rename("candidate"),
            pd.to_numeric(core_portfolio_ret, errors="coerce").rename("core"),
        ],
        axis=1,
        join="inner",
    )
    aligned = aligned.replace([np.inf, -np.inf], np.nan).dropna()
    if aligned.empty:
        return {"tail_corr": 0.0, "same_down_ratio_tail": 0.0, "n_tail_days": 0}

    threshold = float(aligned["core"].quantile(tail_quantile))
    tail = aligned[aligned["core"] <= threshold]
    n_tail = int(len(tail))
    if n_tail == 0:
        return {"tail_corr": 0.0, "same_down_ratio_tail": 0.0, "n_tail_days": 0}

    same_down = (tail["candidate"] < 0.0) & (tail["core"] < 0.0)
    same_down_ratio = float(same_down.mean())

    if n_tail < 2:
        tail_corr = 0.0
    else:
        cand_std = float(tail["candidate"].std(ddof=1))
        core_std = float(tail["core"].std(ddof=1))
        if cand_std == 0.0 or core_std == 0.0:
            tail_corr = 0.0
        else:
            corr = float(tail["candidate"].corr(tail["core"]))
            tail_corr = 0.0 if pd.isna(corr) else corr

    return {
        "tail_corr": float(tail_corr),
        "same_down_ratio_tail": same_down_ratio,
        "n_tail_days": n_tail,
    }


def _extract_return_series(daily: pd.DataFrame) -> pd.Series:
    """Extract normalized trade_date-indexed net_return series from a daily ledger."""
    if daily.empty or "trade_date" not in daily or "net_return" not in daily:
        return pd.Series(dtype=float)
    frame = daily[["trade_date", "net_return"]].copy()
    frame["trade_date"] = _normalize_trade_date(frame["trade_date"])
    frame["net_return"] = pd.to_numeric(frame["net_return"], errors="coerce")
    frame = frame.replace([np.inf, -np.inf], np.nan).dropna(subset=["trade_date", "net_return"])
    if frame.empty:
        return pd.Series(dtype=float)
    frame = frame.drop_duplicates(subset=["trade_date"], keep="last").sort_values("trade_date")
    return pd.Series(
        frame["net_return"].to_numpy(dtype=float),
        index=pd.DatetimeIndex(frame["trade_date"]),
        dtype=float,
    )


def _resolve_core_weights(
    columns: list[str],
    core_weights: dict[str, float] | None,
) -> dict[str, float]:
    """Normalize positive core weights over available core columns, or use equal weights."""
    if not columns:
        return {}
    if core_weights is None:
        equal = 1.0 / len(columns)
        return {col: equal for col in columns}
    raw = {col: float(core_weights.get(col, 0.0)) for col in columns}
    positive = {col: weight for col, weight in raw.items() if np.isfinite(weight) and weight > 0.0}
    total = float(sum(positive.values()))
    if total <= 0.0:
        equal = 1.0 / len(columns)
        return {col: equal for col in columns}
    return {col: positive.get(col, 0.0) / total for col in columns}


def _to_daily_df(returns: pd.Series) -> pd.DataFrame:
    return pd.DataFrame({"trade_date": returns.index, "net_return": returns.to_numpy(dtype=float)})


def _as_float(value: object) -> float:
    if isinstance(value, (bool, np.bool_)):
        return float(int(value))
    if isinstance(value, (int, float, np.integer, np.floating)):
        return float(value)
    return float(str(value))


def _as_int(value: object) -> int:
    if isinstance(value, (bool, np.bool_)):
        return int(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return int(value)
    return int(str(value))


def _evaluate_period(
    candidate_ret: pd.Series,
    core_returns_df: pd.DataFrame,
    core_portfolio_ret: pd.Series,
    config: ResidualConfig,
) -> dict[str, object]:
    ols = compute_ols_residual_stats(
        candidate_ret,
        core_returns_df,
        annualization_days=config.annualization_days,
        newey_west_lags=config.newey_west_lags,
    )
    tail = compute_tail_correlation(
        candidate_ret,
        core_portfolio_ret,
        tail_quantile=config.tail_quantile,
    )
    marginal = combo_marginal(
        _to_daily_df(core_portfolio_ret),
        _to_daily_df(candidate_ret),
        candidate_weight=config.marginal_weight,
    )
    raw_delta_sharpe = _as_float(marginal["delta_sharpe"])
    # combo_marginal uses 252 trading days; rescale when config overrides annualization_days.
    ann_scale = float(np.sqrt(config.annualization_days / float(TRADING_DAYS_PER_YEAR)))
    return {
        **ols,
        **tail,
        "marginal_delta_sharpe": raw_delta_sharpe * ann_scale,
        "marginal_delta_mdd": _as_float(marginal["delta_max_drawdown"]),
        "marginal_weight": float(config.marginal_weight),
        "marginal_evidence_status": marginal["evidence_status"],
    }


def _float_metric(period: dict[str, object], key: str) -> float:
    return _as_float(period[key])


def _int_metric(period: dict[str, object], key: str) -> int:
    return _as_int(period[key])


def evaluate_g3_residual(
    candidate_daily: pd.DataFrame,
    core_daily_by_id: dict[str, pd.DataFrame],
    core_weights: dict[str, float] | None = None,
    config: ResidualConfig | None = None,
) -> dict[str, object]:
    """Evaluate Gate G3 multivariate residual orthogonality and marginal contribution."""
    cfg = config if config is not None else ResidualConfig()
    if cfg.annualization_days <= 0:
        raise ValueError("annualization_days must be positive.")
    cand_ret = _extract_return_series(candidate_daily)
    if cand_ret.empty:
        return {
            "gate": "G3_RESIDUAL_ORTHOGONALITY",
            "status": "WATCH",
            "flags": ["candidate_data_missing"],
            "metrics": {},
            "full_period": {},
            "oos_period": {},
        }
    if not core_daily_by_id:
        return {
            "gate": "G3_RESIDUAL_ORTHOGONALITY",
            "status": "WATCH",
            "flags": ["core_data_missing"],
            "metrics": {},
            "full_period": {},
            "oos_period": {},
        }

    core_series_map: dict[str, pd.Series] = {}
    for strategy_id, core_df in core_daily_by_id.items():
        series = _extract_return_series(core_df)
        if not series.empty:
            core_series_map[str(strategy_id)] = series

    if not core_series_map:
        return {
            "gate": "G3_RESIDUAL_ORTHOGONALITY",
            "status": "WATCH",
            "flags": ["core_data_missing"],
            "metrics": {},
            "full_period": {},
            "oos_period": {},
        }

    core_df_all = pd.DataFrame(core_series_map).sort_index()
    aligned = pd.concat([cand_ret.rename("__candidate__"), core_df_all], axis=1, join="inner")
    aligned = aligned.replace([np.inf, -np.inf], np.nan).dropna()
    core_cols = [col for col in aligned.columns if col != "__candidate__"]
    min_full_obs = max(60, len(core_cols) + 2)
    if len(aligned) < min_full_obs:
        return {
            "gate": "G3_RESIDUAL_ORTHOGONALITY",
            "status": "WATCH",
            "flags": ["insufficient_overlap"],
            "metrics": {"n_obs": int(len(aligned)), "min_full_obs": min_full_obs},
            "full_period": {},
            "oos_period": {},
        }

    weights = _resolve_core_weights(core_cols, core_weights)
    weight_vec = np.array([weights[col] for col in core_cols], dtype=float)

    full_cand = aligned["__candidate__"]
    full_core_df = aligned[core_cols]
    full_core_port = pd.Series(
        full_core_df.to_numpy(dtype=float) @ weight_vec,
        index=aligned.index,
        dtype=float,
    )

    cutoff = aligned.index.max() - pd.DateOffset(years=cfg.oos_years)
    oos_mask = aligned.index > cutoff
    oos_cand = full_cand.loc[oos_mask]
    oos_core_df = full_core_df.loc[oos_mask]
    oos_core_port = full_core_port.loc[oos_mask]

    full_period = _evaluate_period(full_cand, full_core_df, full_core_port, cfg)
    oos_period = _evaluate_period(oos_cand, oos_core_df, oos_core_port, cfg)

    flags: list[str] = []
    reject_flags: list[str] = []
    watch_flags: list[str] = []

    min_oos_obs = max(60, len(core_cols) + 2)
    oos_ready = _int_metric(oos_period, "n_obs") >= min_oos_obs

    for label, period, active in (
        ("full", full_period, True),
        ("oos", oos_period, oos_ready),
    ):
        if not active:
            watch_flags.append("oos_insufficient_sample")
            continue
        res_sharpe = _float_metric(period, "residual_sharpe")
        r_sq = _float_metric(period, "r_squared")
        tail_corr = _float_metric(period, "tail_corr")

        if res_sharpe < cfg.residual_sharpe_reject:
            reject_flags.append(f"{label}_residual_sharpe_below_reject")
        elif res_sharpe < cfg.residual_sharpe_promote:
            watch_flags.append(f"{label}_residual_sharpe_below_promote")

        if r_sq > cfg.r_squared_reject:
            reject_flags.append(f"{label}_r_squared_above_reject")
        elif r_sq > cfg.max_r_squared:
            watch_flags.append(f"{label}_r_squared_above_promote")

        if tail_corr > cfg.tail_corr_reject:
            reject_flags.append(f"{label}_tail_corr_above_reject")
        elif tail_corr > cfg.tail_corr_promote:
            watch_flags.append(f"{label}_tail_corr_above_promote")

    delta_sharpe = _float_metric(full_period, "marginal_delta_sharpe")
    delta_mdd = _float_metric(full_period, "marginal_delta_mdd")
    marginal_ok = (
        delta_sharpe >= cfg.marginal_delta_sharpe_promote
        or delta_mdd >= cfg.marginal_delta_mdd_promote
    )
    if not marginal_ok:
        watch_flags.append("marginal_improvement_below_promote")

    flags.extend(reject_flags)
    flags.extend(watch_flags)

    if reject_flags:
        status = "REJECT"
    elif not watch_flags:
        status = "PASS"
    else:
        status = "WATCH"

    metrics: dict[str, object] = {
        "n_obs": _int_metric(full_period, "n_obs"),
        "oos_n_obs": _int_metric(oos_period, "n_obs"),
        "core_weights": weights,
        "residual_sharpe_full": _float_metric(full_period, "residual_sharpe"),
        "residual_sharpe_oos": _float_metric(oos_period, "residual_sharpe"),
        "alpha_ann_full": _float_metric(full_period, "alpha_ann"),
        "alpha_ann_oos": _float_metric(oos_period, "alpha_ann"),
        "newey_west_t_alpha_full": _float_metric(full_period, "newey_west_t_alpha"),
        "newey_west_t_alpha_oos": _float_metric(oos_period, "newey_west_t_alpha"),
        "r_squared_full": _float_metric(full_period, "r_squared"),
        "r_squared_oos": _float_metric(oos_period, "r_squared"),
        "tail_corr_full": _float_metric(full_period, "tail_corr"),
        "tail_corr_oos": _float_metric(oos_period, "tail_corr"),
        "same_down_ratio_tail_full": _float_metric(full_period, "same_down_ratio_tail"),
        "same_down_ratio_tail_oos": _float_metric(oos_period, "same_down_ratio_tail"),
        "marginal_weight": float(cfg.marginal_weight),
        "marginal_delta_sharpe": delta_sharpe,
        "marginal_delta_mdd": delta_mdd,
    }

    return {
        "gate": "G3_RESIDUAL_ORTHOGONALITY",
        "status": status,
        "flags": flags,
        "metrics": metrics,
        "full_period": full_period,
        "oos_period": oos_period,
    }
