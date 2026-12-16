"""Trial-census and overfitting evidence primitives.

These functions never infer a trial count from ordinary strategy observations.
They require an explicit trial matrix produced by the upstream research system.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def benjamini_hochberg(p_values: pd.Series, alpha: float = 0.05) -> pd.DataFrame:
    """Return BH q-values and rejection flags for an explicit trial family."""
    values = pd.to_numeric(p_values, errors="coerce")
    valid = values.notna() & values.between(0.0, 1.0)
    result = pd.DataFrame({"p_value": values, "fdr_q_value": np.nan, "fdr_reject": False})
    if not valid.any():
        return result
    ordered = values[valid].sort_values()
    n = len(ordered)
    ranks = np.arange(1, n + 1, dtype=float)
    adjusted = (ordered.to_numpy(dtype=float) * n / ranks)[::-1]
    adjusted = np.minimum.accumulate(adjusted)[::-1]
    q_values = pd.Series(adjusted, index=ordered.index).clip(upper=1.0)
    result.loc[q_values.index, "fdr_q_value"] = q_values
    result.loc[q_values.index, "fdr_reject"] = q_values.le(alpha)
    return result


def deflated_sharpe_ratio(
    observed_sharpe: float,
    *,
    trial_count: int,
    observations: int,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> dict[str, float | str]:
    """Approximate DSR while clearly labelling it as a proxy.

    The estimate is intentionally conservative and is not a replacement for
    the upstream analysis_v2 implementation when a reviewed artifact exists.
    """
    if trial_count < 1 or observations < 2:
        return {"dsr": np.nan, "evidence_status": "insufficient_sample"}
    expected_max = float(np.sqrt(2.0 * np.log(max(trial_count, 2))))
    variance_term = 1.0 - skew * observed_sharpe + (kurtosis - 1.0) * observed_sharpe**2 / 4.0
    standard_error = float(np.sqrt(max(variance_term, 1e-12)) / np.sqrt(observations - 1))
    dsr = float((observed_sharpe - expected_max) / standard_error)
    return {"dsr": dsr, "evidence_status": "proxy"}


def probability_of_backtest_overfitting(trials: pd.DataFrame) -> dict[str, float | str]:
    """Estimate PBO from explicit train/test metrics, without inventing folds."""
    required = {"train_metric", "test_metric"}
    if not required.issubset(trials.columns) or len(trials) < 2:
        return {"pbo": np.nan, "evidence_status": "data_missing"}
    frame = trials[["train_metric", "test_metric"]].apply(pd.to_numeric, errors="coerce").dropna()
    if len(frame) < 2:
        return {"pbo": np.nan, "evidence_status": "insufficient_sample"}
    selected_test = float(frame.loc[frame["train_metric"].idxmax(), "test_metric"])
    median_test = float(frame["test_metric"].median())
    return {
        "pbo": float(selected_test < median_test),
        "evidence_status": "proxy",
    }


def _resolve_dsr_observations(trials: pd.DataFrame, observations: int | None) -> int:
    """Resolve return observation count T without conflating it with trial count N."""
    if observations is not None:
        return int(observations)
    for column in ("n_observations", "observations"):
        if column in trials.columns:
            vals = pd.to_numeric(trials[column], errors="coerce").dropna()
            vals = vals[vals > 0]
            if not vals.empty:
                return int(vals.min())
    return 0


def trial_census(
    trials: pd.DataFrame | None,
    *,
    observed_sharpe: float | None = None,
    observations: int | None = None,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Summarize an explicit trial matrix for a review board."""
    if trials is None or trials.empty or "trial_id" not in trials.columns:
        return {
            "trial_count_total": 0,
            "trial_census_status": "missing",
            "fdr_status": "UNAVAILABLE",
            "pbo_status": "UNAVAILABLE",
            "dsr_status": "UNAVAILABLE",
            "evidence_status": "data_missing",
        }
    valid_trial_ids = trials["trial_id"].dropna().astype(str).str.strip()
    valid_trial_ids = valid_trial_ids[valid_trial_ids.ne("")]
    trial_count = int(valid_trial_ids.nunique())
    if trial_count < 1:
        return {
            "trial_count_total": 0,
            "trial_census_status": "missing",
            "fdr_status": "UNAVAILABLE",
            "pbo_status": "UNAVAILABLE",
            "dsr_status": "UNAVAILABLE",
            "evidence_status": "data_missing",
        }
    result: dict[str, Any] = {
        "trial_count_total": trial_count,
        "trial_census_status": "populated",
        "fdr_status": "UNAVAILABLE",
        "pbo_status": "UNAVAILABLE",
        "dsr_status": "UNAVAILABLE",
        "evidence_status": "proxy",
    }
    if "p_value" in trials:
        fdr = benjamini_hochberg(trials["p_value"], alpha=alpha)
        result["fdr_status"] = "PASS" if bool(fdr["fdr_reject"].any()) else "NO_DISCOVERIES"
        result["fdr_rejected_count"] = int(fdr["fdr_reject"].sum())
    pbo = probability_of_backtest_overfitting(trials)
    if pbo["evidence_status"] != "data_missing":
        result["pbo_status"] = pbo["evidence_status"]
        result["pbo"] = pbo["pbo"]
    if observed_sharpe is not None:
        obs_count = _resolve_dsr_observations(trials, observations)
        dsr = deflated_sharpe_ratio(
            float(observed_sharpe),
            trial_count=trial_count,
            observations=obs_count,
        )
        result["dsr_status"] = dsr["evidence_status"]
        result["dsr"] = dsr["dsr"]
    return result
