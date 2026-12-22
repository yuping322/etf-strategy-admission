"""ETF-native replay & Gates 2-4: 2x friction, T+2 lag, PBO, DSR, Placebo, orthogonality."""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import combinations
from statistics import NormalDist

import numpy as np
import pandas as pd

from ..models import StrategyCard
from .hashing import normalize_weights_frame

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
    annualization_days: int = 252
    cash_symbol: str = "511880.SH"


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


def _cagr(rets: pd.Series, ann_days: int = 252) -> float:
    clean = rets.dropna()
    if len(clean) < 2:
        return 0.0
    total = float((1.0 + clean).prod())
    if total <= 0.0:
        return -1.0
    years = len(clean) / float(ann_days)
    return float(total ** (1.0 / max(years, 1e-6)) - 1.0)


def _sharpe(rets: pd.Series, ann_days: int = 252) -> float:
    clean = rets.dropna()
    if len(clean) < 2:
        return 0.0
    sd = float(clean.std(ddof=1))
    return float(clean.mean() / sd * math.sqrt(ann_days)) if sd > 1e-12 else 0.0


def _mdd(rets: pd.Series) -> float:
    clean = rets.dropna()
    if clean.empty:
        return 0.0
    eq = (1.0 + clean).cumprod()
    return float(abs((eq / eq.cummax() - 1.0).min()))


def _skewness(arr: np.ndarray) -> float:
    n = len(arr)
    if n < 3:
        return 0.0
    mu = float(arr.mean())
    sd = float(arr.std(ddof=0))
    if sd <= 1e-12:
        return 0.0
    return float(np.mean(((arr - mu) / sd) ** 3))


def _kurtosis_pearson(arr: np.ndarray) -> float:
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
    """Replay canonical ETF target weights with zero stamp duty, 1x/2x friction, and T+2 lag."""
    if benchmark_mode not in ALLOWED_BENCHMARK_MODES:
        raise ValueError(
            f"unsupported benchmark_mode={benchmark_mode!r}; allowed={ALLOWED_BENCHMARK_MODES}"
        )
    cfg = config or ETFReplayConfig()
    norm_w = normalize_weights_frame(weights_df)

    px = prices.copy()
    px["trade_date"] = pd.to_datetime(px["trade_date"])
    if "adj_factor" in px.columns:
        fac = pd.to_numeric(px["adj_factor"], errors="coerce").fillna(1.0)
        for col in ("open", "close"):
            if col in px.columns:
                px[col] = pd.to_numeric(px[col], errors="coerce") * fac

    close_mat = (
        px.pivot(index="trade_date", columns="security_code", values="close")
        .sort_index()
        .where(lambda f: f > 0.0)
        .ffill()
    )
    if "open" in px.columns:
        open_mat = (
            px.pivot(index="trade_date", columns="security_code", values="open")
            .reindex_like(close_mat)
            .where(lambda f: f > 0.0)
            .fillna(close_mat)
        )
        ret_mat = open_mat.pct_change().fillna(0.0)
    else:
        ret_mat = close_mat.pct_change().fillna(0.0)

    amt_mat = (
        px.pivot(index="trade_date", columns="security_code", values="amount")
        .reindex_like(close_mat)
        .fillna(0.0)
        if "amount" in px.columns
        else None
    )

    w_dates = pd.to_datetime(norm_w["date"])
    w_pivot = (
        norm_w.assign(dt=w_dates)
        .pivot(index="dt", columns="symbol", values="target_weight")
        .reindex(close_mat.index)
        .ffill()
        .fillna(0.0)
    )
    # Align columns to available price symbols
    common_cols = [c for c in w_pivot.columns if c in ret_mat.columns]
    w_exec = w_pivot.reindex(columns=common_cols, fill_value=0.0)
    r_exec = ret_mat.reindex(columns=common_cols, fill_value=0.0)

    # T_close signal -> effective T+1 open (shift 1); T+2 lag -> shift 2
    w_t1 = w_exec.shift(1).fillna(0.0)
    w_t2 = w_exec.shift(2).fillna(0.0)
    delta_w = w_t1.diff().abs().fillna(w_t1.abs())
    daily_turnover_1way = delta_w.sum(axis=1) * 0.5

    # Check tradability rejections (participation cap) among trades meeting min_trade_notional_cny;
    # micro-drifts below min_trade_notional_cny are naturally suppressed by execution deadbands.
    notional_mat = delta_w * cfg.capital_cny
    executable_trades = notional_mat >= cfg.min_trade_notional_cny
    total_trades = int(executable_trades.to_numpy().sum())
    rejected_trades = 0
    if total_trades > 0 and amt_mat is not None:
        amt_aligned = amt_mat.reindex(columns=common_cols, fill_value=0.0)
        too_illiquid = executable_trades & (
            (amt_aligned <= 0.0) | (notional_mat > amt_aligned * cfg.max_participation)
        )
        rejected_trades = int(too_illiquid.to_numpy().sum())
    trade_rej_rate = float(rejected_trades / total_trades) if total_trades > 0 else 0.0

    # One-way friction = commission + slippage + stamp_duty (0 for ETF)
    one_way_cost_1x = cfg.commission_rate + (cfg.slippage_bps / 10_000.0) + cfg.stamp_duty_rate
    gross_1x = (w_t1 * r_exec).sum(axis=1)
    gross_t2 = (w_t2 * r_exec).sum(axis=1)

    # Slice strictly to active window (from first signal date onward)
    first_active = w_dates.min()
    active_mask = close_mat.index >= first_active
    cost_1x = daily_turnover_1way * (2.0 * one_way_cost_1x)
    ret_1x = (gross_1x - cost_1x).loc[active_mask]
    ret_2x = (gross_1x - 2.0 * cost_1x).loc[active_mask]
    ret_t2 = (gross_t2 - cost_1x).loc[active_mask]

    # Benchmark construction
    if benchmark_mode == "absolute":
        bench = pd.Series(0.0, index=ret_1x.index)
    elif benchmark_mode == "equal_weight_universe":
        risk_cols = [c for c in common_cols if c != cfg.cash_symbol] or common_cols
        bench = r_exec.loc[active_mask, risk_cols].mean(axis=1).fillna(0.0)
    else:
        # same_avg_weight_bh: hold average weight of each traded symbol statically + cash residual
        avg_w = w_t1.loc[active_mask].mean(axis=0)
        bench = (r_exec.loc[active_mask].mul(avg_w, axis=1)).sum(axis=1)
        residual_cash = max(0.0, 1.0 - float(avg_w.sum()))
        if (
            residual_cash > 1e-6
            and cfg.cash_symbol in ret_mat.columns
            and cfg.cash_symbol not in common_cols
        ):
            bench = bench + residual_cash * ret_mat.loc[active_mask, cfg.cash_symbol]
        bench = bench.fillna(0.0)

    excess_1x = (ret_1x - bench).fillna(0.0)
    excess_2x = (ret_2x - bench).fillna(0.0)

    cagr_1x = _cagr(ret_1x, cfg.annualization_days)
    cagr_2x = _cagr(ret_2x, cfg.annualization_days)
    ex_cagr_1x = _cagr(excess_1x, cfg.annualization_days)
    ex_cagr_2x = _cagr(excess_2x, cfg.annualization_days)
    sr_1x = _sharpe(ret_1x, cfg.annualization_days)
    sr_t2 = _sharpe(ret_t2, cfg.annualization_days)
    t2_decay = (
        max(0.0, (sr_1x - sr_t2) / max(abs(sr_1x), 1e-6)) if sr_1x > 0.0 else 0.0
    )
    avg_monthly_to = float(daily_turnover_1way.loc[active_mask].mean() * 21.0)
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

    if replay.excess_cagr_2x <= 0.0:
        reasons.append(
            f"STRESS_2X_COST_FAIL: excess_cagr_2x={replay.excess_cagr_2x:.4f} <= 0"
        )
    if replay.trade_rejection_rate > max_trade_rejection_rate:
        reasons.append(
            f"TRADABILITY_REJECT_HIGH: rejection_rate={replay.trade_rejection_rate:.2%} "
            f"> {max_trade_rejection_rate:.0%}"
        )

    raw_to_cap = card.risk_budget.get("max_monthly_turnover")
    to_cap = float(raw_to_cap) if raw_to_cap is not None else None
    if to_cap is not None and replay.avg_monthly_turnover > to_cap + 1e-9:
        reasons.append(
            f"MONTHLY_TURNOVER_EXCEEDED: avg_monthly_to={replay.avg_monthly_turnover:.3f} "
            f"> cap={to_cap:.3f}"
        )

    if replay.t2_lag_decay_ratio > t2_lag_warn_threshold:
        warnings.append(
            f"WARN:T2_LAG_DECAY ({replay.t2_lag_decay_ratio:.1%} > {t2_lag_warn_threshold:.0%})"
        )

    return Gate2Result(
        passed=len(reasons) == 0,
        reasons=tuple(reasons),
        soft_warnings=tuple(warnings),
        cagr_1x=replay.cagr_1x,
        excess_cagr_2x=replay.excess_cagr_2x,
        avg_monthly_turnover=replay.avg_monthly_turnover,
        max_monthly_turnover_cap=to_cap,
        t2_lag_decay_ratio=replay.t2_lag_decay_ratio,
        trade_rejection_rate=replay.trade_rejection_rate,
    )


def _newey_west_alpha(
    excess_ret: pd.Series, max_lag: int = 5, ann_days: int = 252
) -> tuple[float, float]:
    y = excess_ret.dropna().to_numpy(dtype=float)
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


def _effective_sample_size_nw(r: np.ndarray, max_lag: int = 5) -> float:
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
    """Combinatorially Symmetric Cross-Validation (C(8,4)=70 splits) OOS failure probability."""
    r = excess_ret.dropna().to_numpy(dtype=float)
    if len(r) < n_blocks * 5:
        return 0.0
    blocks = [b for b in np.array_split(r, n_blocks) if len(b) > 2]
    s = len(blocks)
    if s < 4 or s % 2 != 0:
        return 0.0
    half = s // 2
    oos_failures = 0
    total_splits = 0
    all_idx = set(range(s))
    for train_idx in combinations(range(s), half):
        test_idx = sorted(all_idx - set(train_idx))
        oos = np.concatenate([blocks[i] for i in test_idx])
        oos_sr = float(oos.mean() / (oos.std(ddof=1) + 1e-12))
        if oos_sr <= 0.0:
            oos_failures += 1
        total_splits += 1
    return float(oos_failures / total_splits) if total_splits > 0 else 0.0


def compute_blp_dsr(rets: pd.Series, n_trials: int) -> float:
    """Bailey & Lopez de Prado (2014) DSR using skewness, kurtosis, and NW n_eff (zero scipy)."""
    r = rets.dropna().to_numpy(dtype=float)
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
    r = excess_ret.dropna().to_numpy(dtype=float)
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

    if alpha_ann <= 0.0 or tstat < min_nw_tstat:
        reasons.append(
            f"NW_ALPHA_WEAK: ann_alpha={alpha_ann:.4f}, nw_tstat={tstat:.2f} < {min_nw_tstat:.2f}"
        )
    if pbo >= max_pbo:
        reasons.append(f"CSCV_PBO_HIGH: pbo={pbo:.3f} >= {max_pbo:.2f}")
    if placebo_p >= max_placebo_p:
        reasons.append(f"PLACEBO_FAIL: p_value={placebo_p:.4f} >= {max_placebo_p:.2f}")
    if dsr < pass_dsr:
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
        dsr >= watch_dsr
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
        nw_alpha_ann=alpha_ann,
        nw_tstat=tstat,
        pbo_cscv=pbo,
        dsr=dsr,
        placebo_pvalue=placebo_p,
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

    cand = replay.daily_returns_1x.dropna()
    ref = reference_returns.copy()
    ref.index = pd.to_datetime(ref.index)
    aligned = pd.concat([cand.rename("__cand__"), ref], axis=1, join="inner").dropna()
    if len(aligned) < 20:
        return Gate4Result(
            passed=False,
            reasons=(
                "ORTHO_INSUFFICIENT_OVERLAP: < 20 overlapping days with reference combos",
            ),
            soft_warnings=(),
            orthogonality_scope="incremental",
            max_corr=1.0,
            delta_sharpe=0.0,
            delta_mdd=0.0,
            recommended_weight_range=(0.0, 0.0),
        )

    c_ser = aligned["__cand__"]
    ref_cols = [c for c in aligned.columns if c != "__cand__"]
    corrs = [float(c_ser.corr(aligned[c])) for c in ref_cols]
    max_corr = max((x for x in corrs if math.isfinite(x)), default=0.0)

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
        if d_sr > best_delta_sr:
            best_delta_sr = d_sr
            best_delta_mdd = d_mdd
            best_w = w

    reasons: list[str] = []
    if max_corr > corr_hard_cap:
        reasons.append(f"CORRELATION_TOO_HIGH: max_corr={max_corr:.3f} > {corr_hard_cap:.2f}")
    if best_delta_sr <= 0.0 and best_delta_mdd <= 0.0:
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
        delta_sharpe=best_delta_sr,
        delta_mdd=best_delta_mdd,
        recommended_weight_range=rec_range,
    )
