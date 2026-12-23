"""ETF-native replay & Gates 2-4: 2x friction, T+2 lag, PBO, DSR, Placebo, orthogonality."""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import combinations
from statistics import NormalDist

import numpy as np
import numpy.typing as npt
import pandas as pd

from ..core.metrics import TRADING_DAYS_PER_YEAR
from ..core.time import SHANGHAI_TZ, normalize_shanghai_utc
from ..models import StrategyCard
from .hashing import CASH_SENTINEL_SYMBOL, normalize_weights_frame

_STD_NORM = NormalDist(0.0, 1.0)

CRISIS_WINDOWS: dict[str, tuple[str, str]] = {
    "2018_bear": ("2018-01-01", "2018-12-31"),
    "2020Q1_covid": ("2020-01-20", "2020-04-30"),
    "2022_stock_bond": ("2022-01-01", "2022-12-31"),
    "2024Q1_liquidity": ("2024-01-01", "2024-03-31"),
}

ALLOWED_BENCHMARK_MODES = ("same_avg_weight_bh", "equal_weight_universe", "absolute")
ALLOWED_ORTHO_SCOPES = ("incremental", "standalone_new_track")


@dataclass(frozen=True)
class ETFReplayConfig:
    commission_rate: float = 0.0002
    slippage_bps: float = 5.0
    stamp_duty_rate: float = 0.0  # ETFs in China A-shares are stamp-duty exempt
    min_trade_notional_cny: float = 3_000.0
    max_participation: float = 0.02
    capital_cny: float = 1_000_000.0
    annualization_days: int = TRADING_DAYS_PER_YEAR
    cash_symbol: str = "511880.SH"
    require_amount_for_liquidity: bool = True


@dataclass(frozen=True)
class ETFReplayResult:
    daily_returns_1x: pd.Series
    daily_returns_2x: pd.Series
    daily_returns_t2_lag: pd.Series
    benchmark_returns: pd.Series
    excess_returns_1x: pd.Series
    excess_returns_2x: pd.Series
    cagr_1x: float
    cagr_2x: float
    excess_cagr_1x: float
    excess_cagr_2x: float
    sharpe_1x: float
    max_drawdown_1x: float
    worst_1d_return: float
    avg_monthly_turnover: float
    t2_lag_decay_ratio: float
    trade_rejection_rate: float
    benchmark_mode: str


@dataclass(frozen=True)
class Gate2Result:
    passed: bool
    reasons: tuple[str, ...]
    soft_warnings: tuple[str, ...]
    cagr_1x: float
    excess_cagr_2x: float
    avg_monthly_turnover: float
    max_monthly_turnover_cap: float | None
    t2_lag_decay_ratio: float
    trade_rejection_rate: float


@dataclass(frozen=True)
class Gate3Result:
    passed: bool
    verdict_tier: str  # "PASS" | "WATCH" | "REJECT"
    reasons: tuple[str, ...]
    soft_warnings: tuple[str, ...]
    nw_alpha_ann: float
    nw_tstat: float
    pbo_cscv: float
    dsr: float
    placebo_pvalue: float
    n_trials_used: int
    crisis_mdds: dict[str, float]
    crisis_w1ds: dict[str, float]


@dataclass(frozen=True)
class Gate4Result:
    passed: bool
    reasons: tuple[str, ...]
    soft_warnings: tuple[str, ...]
    orthogonality_scope: str
    max_corr: float
    delta_sharpe: float
    delta_mdd: float
    recommended_weight_range: tuple[float, float]


def _normalize_dates(values: pd.Series | pd.Index) -> pd.Series:
    utc = normalize_shanghai_utc(pd.Series(values), errors="coerce")
    return utc.dt.tz_convert(SHANGHAI_TZ).dt.tz_localize(None).dt.normalize()


def _finite_array(rets: pd.Series) -> npt.NDArray[np.float64]:
    arr = pd.to_numeric(rets, errors="coerce").to_numpy(dtype=np.float64)
    return arr[np.isfinite(arr)]


def _has_nonfinite(rets: pd.Series) -> bool:
    arr = pd.to_numeric(rets, errors="coerce").to_numpy(dtype=np.float64)
    return bool(np.isinf(arr).any())


def _cagr(rets: pd.Series, ann_days: int = TRADING_DAYS_PER_YEAR) -> float:
    if _has_nonfinite(rets):
        return float("nan")
    clean = _finite_array(rets)
    if len(clean) < 2:
        return 0.0
    total = float(np.prod(1.0 + clean))
    if not math.isfinite(total):
        return float("nan")
    if total <= 0.0:
        return -1.0
    years = len(clean) / float(ann_days)
    return float(total ** (1.0 / max(years, 1e-6)) - 1.0)


def _sharpe(rets: pd.Series, ann_days: int = TRADING_DAYS_PER_YEAR) -> float:
    if _has_nonfinite(rets):
        return float("nan")
    clean = _finite_array(rets)
    if len(clean) < 2:
        return 0.0
    sd = float(clean.std(ddof=1))
    return float(clean.mean() / sd * math.sqrt(ann_days)) if sd > 1e-12 else 0.0


def _mdd(rets: pd.Series) -> float:
    if _has_nonfinite(rets):
        return 1.0
    clean = _finite_array(rets)
    if len(clean) == 0:
        return 0.0
    eq = np.cumprod(1.0 + clean)
    if (eq <= 0.0).any():
        return 1.0
    peak = np.maximum.accumulate(eq)
    return float(abs(np.min(eq / peak - 1.0)))


def _skewness(arr: npt.NDArray[np.float64]) -> float:
    n = len(arr)
    if n < 3:
        return 0.0
    mu = float(arr.mean())
    sd = float(arr.std(ddof=0))
    if sd <= 1e-12:
        return 0.0
    return float(np.mean(((arr - mu) / sd) ** 3))


def _kurtosis_pearson(arr: npt.NDArray[np.float64]) -> float:
    n = len(arr)
    if n < 4:
        return 3.0
    mu = float(arr.mean())
    sd = float(arr.std(ddof=0))
    if sd <= 1e-12:
        return 3.0
    return float(np.mean(((arr - mu) / sd) ** 4))


def simulate_etf_weights_replay(
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    *,
    config: ETFReplayConfig | None = None,
    benchmark_mode: str = "same_avg_weight_bh",
) -> ETFReplayResult:
    """Replay canonical ETF target weights with zero stamp duty, 1x/2x friction, and T+2 lag.

    For ``open``-to-``open`` execution (``open`` column present),
    ``ret_mat[t] = open[t]/open[t-1]-1`` so a signal decided at ``(t-2)_close`` fills at
    ``(t-1)_open`` (``shift(2)``) and earns ``ret_mat[t]``; T+2 open lag is ``shift(3)``.
    For ``close``-to-``close`` fallback (no ``open`` column), primary is ``shift(1)`` and lag is
    ``shift(2)``.
    """
    if benchmark_mode not in ALLOWED_BENCHMARK_MODES:
        raise ValueError(
            f"unsupported benchmark_mode={benchmark_mode!r}; allowed={ALLOWED_BENCHMARK_MODES}"
        )
    cfg = config or ETFReplayConfig()
    norm_w = normalize_weights_frame(weights_df)
    if norm_w.duplicated(subset=["date", "symbol"]).any():
        raise ValueError("weights frame contains duplicate (date, symbol) rows")

    px = prices.copy()
    px["trade_date"] = _normalize_dates(px["trade_date"]).to_numpy()
    if px["trade_date"].isna().any():
        raise ValueError("prices contains invalid trade_date values")
    if px.duplicated(subset=["trade_date", "security_code"]).any():
        raise ValueError("prices contains duplicate (trade_date, security_code) rows")

    if "adj_factor" in px.columns:
        fac = pd.to_numeric(px["adj_factor"], errors="coerce")
        fac_arr = fac.to_numpy(dtype=np.float64)
        if not np.isfinite(fac_arr).all() or (fac_arr <= 0.0).any():
            raise ValueError("prices contains invalid (NaN/inf/non-positive) adj_factor")
        for col in ("open", "close"):
            if col in px.columns:
                px[col] = pd.to_numeric(px[col], errors="coerce") * fac

    close_mat = (
        px.pivot(index="trade_date", columns="security_code", values="close")
        .sort_index()
        .where(lambda f: f > 0.0)
        .ffill()
    )
    has_open = "open" in px.columns
    if has_open:
        open_mat = (
            px.pivot(index="trade_date", columns="security_code", values="open")
            .reindex_like(close_mat)
            .where(lambda f: f > 0.0)
            .fillna(close_mat)
        )
        ret_mat = (
            open_mat.pct_change(fill_method=None)
            .replace([np.inf, -np.inf], np.nan)
            .fillna(0.0)
        )
        primary_lag, delay_lag = 2, 3
    else:
        ret_mat = (
            close_mat.pct_change(fill_method=None)
            .replace([np.inf, -np.inf], np.nan)
            .fillna(0.0)
        )
        primary_lag, delay_lag = 1, 2

    amt_mat = (
        px.pivot(index="trade_date", columns="security_code", values="amount")
        .reindex_like(close_mat)
        .fillna(0.0)
        if "amount" in px.columns
        else None
    )

    w_dates = _normalize_dates(norm_w["date"])
    # Fill missing symbols on each signal date with 0.0 BEFORE reindexing to market dates so
    # exited symbols and explicit __CASH__ liquidations never resurrect stale positions.
    w_pivot = (
        norm_w.assign(dt=w_dates.to_numpy())
        .pivot(index="dt", columns="symbol", values="target_weight")
        .fillna(0.0)
        .reindex(close_mat.index)
        .ffill()
        .fillna(0.0)
    )
    if CASH_SENTINEL_SYMBOL in w_pivot.columns:
        w_pivot = w_pivot.drop(columns=[CASH_SENTINEL_SYMBOL])

    common_cols = [c for c in w_pivot.columns if c in ret_mat.columns]
    w_exec = w_pivot.reindex(columns=common_cols, fill_value=0.0)
    r_exec = ret_mat.reindex(columns=common_cols, fill_value=0.0)

    w_t1 = w_exec.shift(primary_lag).fillna(0.0)
    w_t2 = w_exec.shift(delay_lag).fillna(0.0)
    delta_w = w_t1.diff().abs().fillna(w_t1.abs())
    delta_w_t2 = w_t2.diff().abs().fillna(w_t2.abs())
    daily_turnover_1way = delta_w.sum(axis=1) * 0.5
    daily_turnover_t2 = delta_w_t2.sum(axis=1) * 0.5

    notional_mat = delta_w * cfg.capital_cny
    executable_trades = notional_mat >= cfg.min_trade_notional_cny
    total_trades = int(executable_trades.to_numpy().sum())
    if total_trades > 0:
        if amt_mat is None:
            trade_rej_rate = 1.0 if cfg.require_amount_for_liquidity else 0.0
        else:
            amt_aligned = amt_mat.reindex(columns=common_cols, fill_value=0.0)
            too_illiquid = executable_trades & (
                (amt_aligned <= 0.0) | (notional_mat > amt_aligned * cfg.max_participation)
            )
            rejected_trades = int(too_illiquid.to_numpy().sum())
            trade_rej_rate = float(rejected_trades / total_trades)
    else:
        trade_rej_rate = 0.0

    one_way_cost_1x = cfg.commission_rate + (cfg.slippage_bps / 10_000.0) + cfg.stamp_duty_rate
    gross_1x = (w_t1 * r_exec).sum(axis=1)
    gross_t2 = (w_t2 * r_exec).sum(axis=1)

    first_active = w_dates.min()
    active_mask = close_mat.index >= first_active
    cost_1x = daily_turnover_1way * (2.0 * one_way_cost_1x)
    cost_t2 = daily_turnover_t2 * (2.0 * one_way_cost_1x)
    ret_1x = (gross_1x - cost_1x).loc[active_mask]
    ret_2x = (gross_1x - 2.0 * cost_1x).loc[active_mask]
    ret_t2 = (gross_t2 - cost_t2).loc[active_mask]

    if benchmark_mode == "absolute":
        bench = pd.Series(0.0, index=ret_1x.index)
    elif benchmark_mode == "equal_weight_universe":
        risk_cols = [c for c in common_cols if c != cfg.cash_symbol] or common_cols
        bench = (
            r_exec.loc[active_mask, risk_cols].mean(axis=1).fillna(0.0)
            if risk_cols
            else pd.Series(0.0, index=ret_1x.index)
        )
    else:
        # Unallocated cash earns 0.0 symmetrically in both strategy and same_avg_weight_bh.
        avg_w = w_t1.loc[active_mask].mean(axis=0)
        bench = (r_exec.loc[active_mask].mul(avg_w, axis=1)).sum(axis=1).fillna(0.0)

    excess_1x = (ret_1x - bench).fillna(0.0)
    excess_2x = (ret_2x - bench).fillna(0.0)

    cagr_1x = _cagr(ret_1x, cfg.annualization_days)
    cagr_2x = _cagr(ret_2x, cfg.annualization_days)
    ex_cagr_1x = _cagr(excess_1x, cfg.annualization_days)
    ex_cagr_2x = _cagr(excess_2x, cfg.annualization_days)
    sr_1x = _sharpe(ret_1x, cfg.annualization_days)
    sr_t2 = _sharpe(ret_t2, cfg.annualization_days)
    if math.isfinite(sr_1x) and math.isfinite(sr_t2) and sr_1x > 0.0:
        t2_decay = max(0.0, (sr_1x - sr_t2) / max(abs(sr_1x), 1e-6))
    else:
        t2_decay = 0.0
    active_to = daily_turnover_1way.loc[active_mask]
    avg_monthly_to = float(active_to.mean() * 21.0) if not active_to.empty else float("nan")
    w1d = float(ret_1x.min()) if not ret_1x.empty else 0.0

    return ETFReplayResult(
        daily_returns_1x=ret_1x,
        daily_returns_2x=ret_2x,
        daily_returns_t2_lag=ret_t2,
        benchmark_returns=bench,
        excess_returns_1x=excess_1x,
        excess_returns_2x=excess_2x,
        cagr_1x=cagr_1x,
        cagr_2x=cagr_2x,
        excess_cagr_1x=ex_cagr_1x,
        excess_cagr_2x=ex_cagr_2x,
        sharpe_1x=sr_1x,
        max_drawdown_1x=_mdd(ret_1x),
        worst_1d_return=w1d,
        avg_monthly_turnover=avg_monthly_to,
        t2_lag_decay_ratio=t2_decay,
        trade_rejection_rate=trade_rej_rate,
        benchmark_mode=benchmark_mode,
    )


def run_gate2(
    *,
    card: StrategyCard,
    replay: ETFReplayResult,
    max_trade_rejection_rate: float = 0.15,
    t2_lag_warn_threshold: float = 0.20,
) -> Gate2Result:
    """Gate 2: ETF 2x friction survival, monthly turnover cap, tradability, and T+2 lag warning."""
    reasons: list[str] = []
    warnings: list[str] = []

    if replay.daily_returns_1x.empty:
        reasons.append("EMPTY_ACTIVE_SAMPLE")
    if not math.isfinite(replay.excess_cagr_2x) or replay.excess_cagr_2x <= 0.0:
        reasons.append(f"STRESS_2X_COST_FAIL: excess_cagr_2x={replay.excess_cagr_2x:.4f} <= 0")
    if (
        not math.isfinite(replay.trade_rejection_rate)
        or replay.trade_rejection_rate > max_trade_rejection_rate
    ):
        reasons.append(
            f"TRADABILITY_REJECT_HIGH: rejection_rate={replay.trade_rejection_rate:.2%} "
            f"> {max_trade_rejection_rate:.0%}"
        )

    raw_to_cap = card.risk_budget.get("max_monthly_turnover")
    to_cap = float(raw_to_cap) if raw_to_cap is not None else None
    if not math.isfinite(replay.avg_monthly_turnover):
        reasons.append("TURNOVER_NON_FINITE")
    elif to_cap is not None and replay.avg_monthly_turnover > to_cap + 1e-9:
        reasons.append(
            f"MONTHLY_TURNOVER_EXCEEDED: avg_monthly_to={replay.avg_monthly_turnover:.3f} "
            f"> cap={to_cap:.3f}"
        )

    if (
        math.isfinite(replay.t2_lag_decay_ratio)
        and replay.t2_lag_decay_ratio > t2_lag_warn_threshold
    ):
        warnings.append(
            f"WARN:T2_LAG_DECAY ({replay.t2_lag_decay_ratio:.1%} > {t2_lag_warn_threshold:.0%})"
        )

    safe_to = replay.avg_monthly_turnover if math.isfinite(replay.avg_monthly_turnover) else 0.0
    safe_ex2 = replay.excess_cagr_2x if math.isfinite(replay.excess_cagr_2x) else -1.0
    safe_c1 = replay.cagr_1x if math.isfinite(replay.cagr_1x) else -1.0
    return Gate2Result(
        passed=len(reasons) == 0,
        reasons=tuple(reasons),
        soft_warnings=tuple(warnings),
        cagr_1x=safe_c1,
        excess_cagr_2x=safe_ex2,
        avg_monthly_turnover=safe_to,
        max_monthly_turnover_cap=to_cap,
        t2_lag_decay_ratio=replay.t2_lag_decay_ratio,
        trade_rejection_rate=replay.trade_rejection_rate,
    )


def _newey_west_alpha(
    excess_ret: pd.Series, max_lag: int = 5, ann_days: int = TRADING_DAYS_PER_YEAR
) -> tuple[float, float]:
    if _has_nonfinite(excess_ret):
        return float("nan"), float("nan")
    y = _finite_array(excess_ret)
    n = len(y)
    if n < 30:
        return 0.0, 0.0
    mu = float(y.mean())
    resid = y - mu
    var0 = float(np.dot(resid, resid))
    lags = min(max_lag, max(1, n // 10))
    hac = var0
    for lag in range(1, lags + 1):
        w = 1.0 - lag / (lags + 1.0)
        cov_l = float(np.dot(resid[lag:], resid[:-lag]))
        hac += 2.0 * w * cov_l
    se_mean = math.sqrt(max(hac, 1e-18)) / float(n)
    tstat = mu / se_mean if se_mean > 0.0 else 0.0
    return float(mu * ann_days), float(tstat)


def _effective_sample_size_nw(r: npt.NDArray[np.float64], max_lag: int = 5) -> float:
    n = len(r)
    if n < 10:
        return float(n)
    rc = r - r.mean()
    var = float(np.dot(rc, rc))
    if var <= 1e-18:
        return float(n)
    acf_sum = 0.0
    lags = min(max_lag, n // 5)
    for lag in range(1, lags + 1):
        w = 1.0 - lag / (lags + 1.0)
        rho = float(np.dot(rc[lag:], rc[:-lag]) / var)
        acf_sum += w * rho
    denom = max(0.25, 1.0 + 2.0 * acf_sum)
    return float(max(5.0, n / denom))


def compute_cscv_pbo(excess_ret: pd.Series, n_blocks: int = 8) -> float:
    """Half-sample CSCV-style OOS failure probability (fail closed to 1.0 if invalid/short)."""
    if _has_nonfinite(excess_ret):
        return 1.0
    r = _finite_array(excess_ret)
    if n_blocks < 4 or n_blocks % 2 != 0 or len(r) < n_blocks * 5:
        return 1.0
    blocks = [b for b in np.array_split(r, n_blocks) if len(b) > 2]
    s = len(blocks)
    if s < 4 or s % 2 != 0:
        return 1.0
    half = s // 2
    oos_failures = 0
    total_splits = 0
    all_idx = set(range(s))
    for train_idx in combinations(range(s), half):
        test_idx = sorted(all_idx - set(train_idx))
        oos = np.concatenate([blocks[i] for i in test_idx])
        oos_sr = float(oos.mean() / (oos.std(ddof=1) + 1e-12))
        if not math.isfinite(oos_sr) or oos_sr <= 0.0:
            oos_failures += 1
        total_splits += 1
    return float(oos_failures / total_splits) if total_splits > 0 else 1.0


def compute_blp_dsr(rets: pd.Series, n_trials: int) -> float:
    """Bailey & Lopez de Prado (2014) DSR using skewness, kurtosis, and NW n_eff (zero scipy)."""
    if _has_nonfinite(rets):
        return 0.0
    r = _finite_array(rets)
    if len(r) < 20:
        return 0.0
    std = float(r.std(ddof=1))
    if std <= 1e-12:
        return 0.0
    sr_daily = float(r.mean() / std)
    n_eff = _effective_sample_size_nw(r)
    g3 = _skewness(r)
    g4 = _kurtosis_pearson(r)

    var_sr = max(
        1e-12,
        (1.0 - g3 * sr_daily + ((g4 - 1.0) / 4.0) * (sr_daily**2)) / max(1.0, n_eff - 1.0),
    )
    se_sr = math.sqrt(var_sr)
    trials = max(1, int(n_trials))
    if trials == 1:
        sr_star = 0.0
    else:
        euler_gamma = 0.5772156649
        z1 = _STD_NORM.inv_cdf(1.0 - 1.0 / trials)
        z2 = _STD_NORM.inv_cdf(1.0 - 1.0 / (trials * math.e))
        sr_star = se_sr * ((1.0 - euler_gamma) * z1 + euler_gamma * z2)
    return float(_STD_NORM.cdf((sr_daily - sr_star) / max(se_sr, 1e-9)))


def compute_block_placebo_pvalue(
    excess_ret: pd.Series, n_perm: int = 200, block_size: int = 10
) -> float:
    """Deterministic sign-flipping block permutation placebo test (seed=0)."""
    if _has_nonfinite(excess_ret):
        return 1.0
    r = _finite_array(excess_ret)
    n = len(r)
    if n < 30:
        return 1.0
    obs_sr = float(r.mean() / (r.std(ddof=1) + 1e-12))
    n_blocks = max(1, (n + block_size - 1) // block_size)
    rng = np.random.default_rng(0)
    ge_count = 0
    for _ in range(n_perm):
        signs = rng.choice([-1.0, 1.0], size=n_blocks)
        mask = np.repeat(signs, block_size)[:n]
        perm = r * mask
        p_sr = float(perm.mean() / (perm.std(ddof=1) + 1e-12))
        if p_sr >= obs_sr:
            ge_count += 1
    return float((ge_count + 1) / (n_perm + 1))


def run_gate3(
    *,
    replay: ETFReplayResult,
    n_trials: int,
    pass_dsr: float = 0.95,
    watch_dsr: float = 0.80,
    max_pbo: float = 0.50,
    max_placebo_p: float = 0.05,
    min_nw_tstat: float = 1.65,
) -> Gate3Result:
    """Gate 3: NW timing alpha, CSCV PBO, BLP DSR with TrialLedger, Placebo, crisis slices."""
    reasons: list[str] = []
    warnings: list[str] = []

    alpha_ann, tstat = _newey_west_alpha(replay.excess_returns_1x)
    pbo = compute_cscv_pbo(replay.excess_returns_1x)
    dsr = compute_blp_dsr(replay.excess_returns_1x, n_trials=n_trials)
    placebo_p = compute_block_placebo_pvalue(replay.excess_returns_1x)

    if (
        not math.isfinite(alpha_ann)
        or not math.isfinite(tstat)
        or alpha_ann <= 0.0
        or tstat < min_nw_tstat
    ):
        reasons.append(
            f"NW_ALPHA_WEAK: ann_alpha={alpha_ann:.4f}, nw_tstat={tstat:.2f} < {min_nw_tstat:.2f}"
        )
    if not math.isfinite(pbo) or pbo >= max_pbo:
        reasons.append(f"CSCV_PBO_HIGH: pbo={pbo:.3f} >= {max_pbo:.2f}")
    if not math.isfinite(placebo_p) or placebo_p >= max_placebo_p:
        reasons.append(f"PLACEBO_FAIL: p_value={placebo_p:.4f} >= {max_placebo_p:.2f}")
    if not math.isfinite(dsr) or dsr < pass_dsr:
        reasons.append(f"BLP_DSR_LOW: dsr={dsr:.4f} < {pass_dsr:.2f} (n_trials={n_trials})")

    crisis_mdds: dict[str, float] = {}
    crisis_w1ds: dict[str, float] = {}
    r1 = replay.daily_returns_1x
    for label, (s_dt, e_dt) in CRISIS_WINDOWS.items():
        sl = r1.loc[(r1.index >= pd.Timestamp(s_dt)) & (r1.index <= pd.Timestamp(e_dt))]
        if len(sl) >= 5:
            crisis_mdds[label] = round(_mdd(sl), 6)
            crisis_w1ds[label] = round(float(sl.min()), 6)

    if not reasons:
        verdict_tier = "PASS"
    elif (
        math.isfinite(dsr)
        and math.isfinite(pbo)
        and math.isfinite(replay.excess_cagr_2x)
        and dsr >= watch_dsr
        and pbo < min(0.55, max_pbo + 0.05)
        and replay.excess_cagr_2x > 0.0
    ):
        verdict_tier = "WATCH"
        warnings.append("INFO:GATE3_WATCH_TIER")
    else:
        verdict_tier = "REJECT"

    return Gate3Result(
        passed=verdict_tier == "PASS",
        verdict_tier=verdict_tier,
        reasons=tuple(reasons),
        soft_warnings=tuple(warnings),
        nw_alpha_ann=alpha_ann if math.isfinite(alpha_ann) else 0.0,
        nw_tstat=tstat if math.isfinite(tstat) else 0.0,
        pbo_cscv=pbo if math.isfinite(pbo) else 1.0,
        dsr=dsr if math.isfinite(dsr) else 0.0,
        placebo_pvalue=placebo_p if math.isfinite(placebo_p) else 1.0,
        n_trials_used=max(1, int(n_trials)),
        crisis_mdds=crisis_mdds,
        crisis_w1ds=crisis_w1ds,
    )


def run_gate4(
    *,
    replay: ETFReplayResult,
    reference_returns: pd.DataFrame | None = None,
    ortho_scope: str = "incremental",
    corr_hard_cap: float = 0.75,
) -> Gate4Result:
    """Gate 4: Orthogonality & marginal Sharpe/MDD increment against active ETF combos."""
    if ortho_scope not in ALLOWED_ORTHO_SCOPES:
        raise ValueError(f"invalid ortho_scope={ortho_scope!r}; allowed={ALLOWED_ORTHO_SCOPES}")

    if ortho_scope == "standalone_new_track":
        return Gate4Result(
            passed=True,
            reasons=(),
            soft_warnings=("INFO:STANDALONE_NEW_TRACK_ONLY",),
            orthogonality_scope="standalone_new_track",
            max_corr=0.0,
            delta_sharpe=0.0,
            delta_mdd=0.0,
            recommended_weight_range=(0.05, 0.20),
        )

    if reference_returns is None or reference_returns.empty:
        return Gate4Result(
            passed=False,
            reasons=(
                "REFERENCE_COMBOS_MISSING: incremental Gate 4 requires reference combo returns",
            ),
            soft_warnings=(),
            orthogonality_scope="incremental",
            max_corr=1.0,
            delta_sharpe=0.0,
            delta_mdd=0.0,
            recommended_weight_range=(0.0, 0.0),
        )

    cand = replay.daily_returns_1x.copy()
    cand.index = pd.DatetimeIndex(_normalize_dates(cand.index))
    cand = cand.loc[cand.index.notna()].dropna()

    ref = reference_returns.copy()
    ref.index = pd.DatetimeIndex(_normalize_dates(ref.index))
    ref = ref.loc[ref.index.notna()]
    ref = ref.groupby(level=0).last()

    cand_col = "__cand__"
    while cand_col in ref.columns:
        cand_col += "_"

    aligned = pd.concat([cand.rename(cand_col), ref], axis=1, join="inner")
    aligned = aligned.replace([np.inf, -np.inf], np.nan).dropna()
    if len(aligned) < 20:
        return Gate4Result(
            passed=False,
            reasons=("ORTHO_INSUFFICIENT_OVERLAP: < 20 overlapping days with reference combos",),
            soft_warnings=(),
            orthogonality_scope="incremental",
            max_corr=1.0,
            delta_sharpe=0.0,
            delta_mdd=0.0,
            recommended_weight_range=(0.0, 0.0),
        )

    c_ser = aligned[cand_col]
    ref_cols = [c for c in aligned.columns if c != cand_col]
    c_std = float(c_ser.std(ddof=1))
    corrs = [
        float(c_ser.corr(aligned[c]))
        if (c_std > 0.0 and float(aligned[c].std(ddof=1)) > 0.0)
        else float("nan")
        for c in ref_cols
    ]
    finite_corrs = [x for x in corrs if math.isfinite(x)]
    if not finite_corrs:
        return Gate4Result(
            passed=False,
            reasons=("ORTHO_NO_FINITE_CORRELATION: reference returns have zero variance",),
            soft_warnings=(),
            orthogonality_scope="incremental",
            max_corr=1.0,
            delta_sharpe=0.0,
            delta_mdd=0.0,
            recommended_weight_range=(0.0, 0.0),
        )
    max_corr = max(finite_corrs)

    base_port = aligned[ref_cols].mean(axis=1)
    base_sr = _sharpe(base_port)
    base_mdd = _mdd(base_port)

    best_delta_sr = -1e9
    best_delta_mdd = -1e9
    best_w = 0.0
    for w in (0.05, 0.10, 0.15, 0.20, 0.25, 0.30):
        blend = (1.0 - w) * base_port + w * c_ser
        d_sr = _sharpe(blend) - base_sr
        d_mdd = base_mdd - _mdd(blend)
        if math.isfinite(d_sr) and d_sr > best_delta_sr:
            best_delta_sr = d_sr
            best_delta_mdd = d_mdd
            best_w = w

    reasons: list[str] = []
    if max_corr > corr_hard_cap:
        reasons.append(f"CORRELATION_TOO_HIGH: max_corr={max_corr:.3f} > {corr_hard_cap:.2f}")
    if (
        not math.isfinite(best_delta_sr)
        or not math.isfinite(best_delta_mdd)
        or (best_delta_sr <= 0.0 and best_delta_mdd <= 0.0)
    ):
        reasons.append(
            f"NO_MARGINAL_INCREMENT: delta_sharpe={best_delta_sr:.4f}, "
            f"delta_mdd={best_delta_mdd:.4f}"
        )

    rec_range = (
        (round(max(0.05, best_w - 0.05), 2), round(min(0.30, best_w + 0.05), 2))
        if not reasons
        else (0.0, 0.0)
    )
    return Gate4Result(
        passed=len(reasons) == 0,
        reasons=tuple(reasons),
        soft_warnings=(),
        orthogonality_scope="incremental",
        max_corr=max_corr,
        delta_sharpe=best_delta_sr if math.isfinite(best_delta_sr) else 0.0,
        delta_mdd=best_delta_mdd if math.isfinite(best_delta_mdd) else 0.0,
        recommended_weight_range=rec_range,
    )
