"""Implementations of the 5 independent red-team gates (RT-1 through RT-5) and invariants."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from ...data.splice import SpliceConfig, build_spliced_price_panel
from ..gates import ETFReplayConfig, simulate_etf_weights_replay
from ..hashing import CASH_SENTINEL_SYMBOL, normalize_weights_frame
from .metrics import (
    TRADING_DAYS_PER_YEAR,
    annualized_return,
    annualized_sharpe,
    block_bootstrap_mdd,
    build_same_avg_weight_static_benchmark,
    build_static_equal_weight_benchmark,
    calmar_ratio,
    compute_ex_top_k_stats,
    crisis_correlation,
    extract_roundtrip_trades,
    max_drawdown,
    normalize_shanghai_dates,
)
from .models import CheckResult, GateStatus, ParamSpec, RedTeamPolicy

# Callable signature: (prices, instruments, params) -> canonical target weights DataFrame
StrategyWeightsFn = Callable[
    [pd.DataFrame, pd.DataFrame, Mapping[str, int | float]],
    pd.DataFrame,
]


def load_macro_bucket_map(path: str | Path) -> dict[str, str]:
    """Load `{symbol: macro_bucket}` mapping from `config/instrument_macro_buckets.yaml`."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        return {}
    instruments = raw.get("instruments", {})
    if not isinstance(instruments, Mapping):
        return {}
    return {
        str(sym): str(meta.get("macro_bucket", ""))
        for sym, meta in instruments.items()
        if isinstance(meta, Mapping) and meta.get("macro_bucket")
    }


def _breaches_min(value: float, threshold: float) -> bool:
    """Fail-closed lower-bound breach check: non-finite values always breach."""
    return (not math.isfinite(value)) or value < threshold


def _breaches_max(value: float, threshold: float) -> bool:
    """Fail-closed upper-bound breach check: non-finite values always breach."""
    return (not math.isfinite(value)) or value > threshold


def _to_canonical_weights_input(weights_df: pd.DataFrame) -> pd.DataFrame:
    if "target_weight" not in weights_df.columns and "weight" in weights_df.columns:
        out = weights_df.copy()
        out["target_weight"] = out["weight"]
        if "cash_target_weight" not in out.columns:
            out["cash_target_weight"] = 0.0
        return out
    return weights_df


def _replay_daily_returns(
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    *,
    cost_bps_per_side: float = 5.0,
) -> pd.Series:
    """Replay canonical weights with deterministic one-side friction (bps)."""
    cfg = ETFReplayConfig(
        commission_rate=0.0,
        slippage_bps=float(cost_bps_per_side),
        stamp_duty_rate=0.0,
        require_amount_for_liquidity=False,
    )
    res = simulate_etf_weights_replay(
        _to_canonical_weights_input(weights_df), prices, config=cfg
    )
    return res.daily_returns_1x


def validate_weights_invariants(
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    policy: RedTeamPolicy,
) -> CheckResult:
    """Enforce weight-sum bounds, non-negativity, finiteness, and warmup window."""
    reasons: list[str] = []
    if weights_df.empty:
        return CheckResult(
            gate_id="INVARIANTS",
            status="FAIL_CLOSED",
            reasons=("EMPTY_WEIGHTS_FRAME",),
        )

    w = _to_canonical_weights_input(weights_df).copy()
    w["weight"] = pd.to_numeric(w["target_weight"], errors="coerce")
    if w["weight"].isna().any() or not np.isfinite(w["weight"].to_numpy(dtype=np.float64)).all():
        reasons.append("NON_FINITE_WEIGHTS")

    min_w = float(w["weight"].min())
    if min_w < policy.min_weight:
        reasons.append("NEGATIVE_WEIGHT_DETECTED")

    w["date"] = normalize_shanghai_dates(w["date"]).to_numpy()
    if w["date"].isna().any():
        reasons.append("INVALID_WEIGHT_DATE")
    elif w.duplicated(subset=["date", "symbol"]).any():
        reasons.append("DUPLICATE_WEIGHT_ROWS")

    daily_sum = w.groupby("date")["weight"].sum()
    max_sum = float(daily_sum.max()) if not daily_sum.empty else 0.0
    if max_sum > policy.max_weight_sum:
        reasons.append("WEIGHT_SUM_EXCEEDED")

    # Validate price dates and duplicates fail-closed before downstream pivots
    warmup_breaches = 0
    if not prices.empty:
        px_norm_dates = normalize_shanghai_dates(prices["trade_date"])
        if px_norm_dates.isna().any():
            reasons.append("INVALID_PRICE_DATE")
        else:
            px_key = pd.DataFrame(
                {
                    "trade_date": px_norm_dates.to_numpy(),
                    "security_code": prices["security_code"].to_numpy(),
                }
            )
            if px_key.duplicated(subset=["trade_date", "security_code"]).any():
                reasons.append("DUPLICATE_PRICE_ROWS")

    # Warmup check: non-cash active allocation before min_warmup_trading_days
    if not prices.empty and policy.min_warmup_trading_days > 0:
        px_dates = pd.Series(
            sorted(normalize_shanghai_dates(prices["trade_date"]).dropna().unique())
        )
        if len(px_dates) > policy.min_warmup_trading_days:
            warmup_cutoff = px_dates.iloc[policy.min_warmup_trading_days - 1]
            non_cash = w[
                (w["symbol"].astype(str) != CASH_SENTINEL_SYMBOL) & (w["weight"] > 1e-6)
            ]
            early = non_cash[non_cash["date"] <= warmup_cutoff]
            warmup_breaches = int(early["date"].nunique())
            if warmup_breaches > 0:
                reasons.append("WARMUP_VIOLATION")

    status: GateStatus = "FAIL_CLOSED" if reasons else "PASS"
    return CheckResult(
        gate_id="INVARIANTS",
        status=status,
        metrics={
            "max_daily_weight_sum": max_sum,
            "min_weight": min_w,
            "warmup_breach_days": float(warmup_breaches),
        },
        reasons=tuple(reasons),
    )


def run_rt1_pool_bias(
    *,
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    policy: RedTeamPolicy,
    base_params: Mapping[str, int | float] | None = None,
    run_weights_fn: StrategyWeightsFn | None = None,
    expanded_prices: pd.DataFrame | None = None,
    expanded_instruments: pd.DataFrame | None = None,
) -> CheckResult:
    """RT-1: Pool-bias stripping (513100/518880/511010) & zero-code static rebalance Alpha."""
    reasons: list[str] = []
    metrics: dict[str, float] = {}
    artifacts: dict[str, Any] = {}
    skipped_subchecks: list[str] = []

    strat_rets = _replay_daily_returns(
        weights_df, prices, cost_bps_per_side=policy.static_bench_cost_bps
    )
    used_symbols = sorted(
        {
            str(s)
            for s in weights_df["symbol"].dropna().unique()
            if str(s) != CASH_SENTINEL_SYMBOL
        }
    )
    eq_bench = build_static_equal_weight_benchmark(
        prices, universe=used_symbols, cost_bps_per_side=policy.static_bench_cost_bps
    )
    same_avg_bench = build_same_avg_weight_static_benchmark(
        weights_df, prices, cost_bps_per_side=policy.static_bench_cost_bps
    )
    primary_bench = (
        same_avg_bench
        if policy.static_bench_mode == "same_avg_weight_monthly_rebalance"
        else eq_bench
    )
    aligned = pd.concat(
        [strat_rets.rename("s"), primary_bench.rename("b"), eq_bench.rename("eq")],
        axis=1,
    ).dropna()
    strat_cagr = annualized_return(aligned["s"]) if not aligned.empty else 0.0
    bench_cagr = annualized_return(aligned["b"]) if not aligned.empty else 0.0
    eq_cagr = annualized_return(aligned["eq"]) if not aligned.empty else 0.0
    alpha_vs_static = strat_cagr - bench_cagr
    base_sharpe = annualized_sharpe(aligned["s"]) if not aligned.empty else 0.0

    metrics["strat_cagr"] = strat_cagr
    metrics["static_bench_cagr"] = bench_cagr
    metrics["equal_weight_bench_cagr"] = eq_cagr
    metrics["alpha_vs_static_ann"] = alpha_vs_static
    metrics["alpha_vs_equal_weight_ann"] = strat_cagr - eq_cagr
    metrics["base_sharpe"] = base_sharpe

    if _breaches_min(alpha_vs_static, policy.min_alpha_vs_static_ann):
        reasons.append("ALPHA_BELOW_STATIC_BENCH")

    # Single-asset substitution audit
    max_sharpe_decay = 0.0
    avail_syms = set(prices["security_code"].astype(str).unique())
    if run_weights_fn is not None:
        params = dict(base_params or {})
        for core_sym, candidates in policy.substitutions.items():
            if core_sym not in used_symbols:
                continue
            sub_sym = next((c for c in candidates if c in avail_syms and c != core_sym), None)
            if sub_sym is None:
                continue
            # Swap core_sym's price series with sub_sym's price series while keeping code slot
            mod_px = prices[prices["security_code"].astype(str) != core_sym].copy()
            sub_rows = prices[prices["security_code"].astype(str) == sub_sym].copy()
            sub_rows["security_code"] = core_sym
            mod_px = pd.concat([mod_px, sub_rows], ignore_index=True)

            sub_w = run_weights_fn(mod_px, instruments, params)
            sub_rets = _replay_daily_returns(
                sub_w, mod_px, cost_bps_per_side=policy.static_bench_cost_bps
            )
            sub_aligned = pd.concat(
                [aligned["s"].rename("base"), sub_rets.rename("sub")], axis=1
            ).dropna()
            ref_sharpe = (
                annualized_sharpe(sub_aligned["base"]) if not sub_aligned.empty else base_sharpe
            )
            sub_sharpe = annualized_sharpe(sub_aligned["sub"]) if not sub_aligned.empty else 0.0
            decay = (ref_sharpe - sub_sharpe) / max(abs(ref_sharpe), 1e-6)
            metrics[f"sub_drop_{core_sym}_sharpe"] = sub_sharpe
            metrics[f"sub_drop_{core_sym}_decay"] = decay
            max_sharpe_decay = max(max_sharpe_decay, decay)

        if _breaches_max(max_sharpe_decay, policy.max_single_drop_sharpe_decay):
            reasons.append("POOL_BIAS_SINGLE_ASSET_DEPENDENCY")
    else:
        skipped_subchecks.append("single_asset_substitution")

    metrics["max_single_drop_sharpe_decay"] = max_sharpe_decay

    # Expanded 50-ETF pool audit (when provided)
    if expanded_prices is not None and run_weights_fn is not None:
        exp_inst = expanded_instruments if expanded_instruments is not None else instruments
        exp_w = run_weights_fn(expanded_prices, exp_inst, dict(base_params or {}))
        exp_rets = _replay_daily_returns(
            exp_w, expanded_prices, cost_bps_per_side=policy.static_bench_cost_bps
        )
        exp_eq_bench = build_static_equal_weight_benchmark(
            expanded_prices, cost_bps_per_side=policy.static_bench_cost_bps
        )
        exp_same_bench = build_same_avg_weight_static_benchmark(
            exp_w, expanded_prices, cost_bps_per_side=policy.static_bench_cost_bps
        )
        exp_primary = (
            exp_same_bench
            if policy.static_bench_mode == "same_avg_weight_monthly_rebalance"
            else exp_eq_bench
        )
        exp_aligned = pd.concat(
            [exp_rets.rename("s"), exp_primary.rename("b"), exp_eq_bench.rename("eq")],
            axis=1,
        ).dropna()
        exp_excess = (
            annualized_return(exp_aligned["s"]) - annualized_return(exp_aligned["b"])
            if not exp_aligned.empty
            else -1.0
        )
        exp_eq_excess = (
            annualized_return(exp_aligned["s"]) - annualized_return(exp_aligned["eq"])
            if not exp_aligned.empty
            else -1.0
        )
        metrics["expanded_pool_excess_ann"] = exp_excess
        metrics["expanded_pool_equal_weight_excess_ann"] = exp_eq_excess
        if _breaches_min(exp_excess, policy.min_expanded_pool_excess_ann):
            reasons.append("EXPANDED_POOL_EXCESS_FAILED")
    else:
        skipped_subchecks.append("expanded_pool_audit")

    if skipped_subchecks:
        artifacts["skipped_subchecks"] = skipped_subchecks
    status: GateStatus = "REJECT" if reasons else "PASS"
    return CheckResult(
        gate_id="RT-1",
        status=status,
        metrics=metrics,
        reasons=tuple(reasons),
        artifacts=artifacts,
    )


def run_rt2_listing_audit(
    *,
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    policy: RedTeamPolicy,
    base_params: Mapping[str, int | float] | None = None,
    run_weights_fn: StrategyWeightsFn | None = None,
    spliced_prices: pd.DataFrame | None = None,
    proxy_index_prices: pd.DataFrame | None = None,
    instrument_meta: Mapping[str, dict[str, Any]] | None = None,
) -> CheckResult:
    """RT-2: Real listing-date audit & 2015-2020 stealth-cash crisis window proxy backfill."""
    reasons: list[str] = []
    metrics: dict[str, float] = {}
    artifacts: dict[str, Any] = {}

    used_symbols = sorted(
        {
            str(s)
            for s in weights_df["symbol"].dropna().unique()
            if str(s) != CASH_SENTINEL_SYMBOL
        }
    )
    if not used_symbols:
        return CheckResult(
            gate_id="RT-2",
            status="FAIL_CLOSED",
            reasons=("NO_NON_CASH_SYMBOLS",),
        )

    placeholder_set = set(policy.reject_placeholder_listing_dates)
    inst_map: dict[str, str] = {}
    if not instruments.empty and "security_code" in instruments.columns:
        ld_col = "listing_date" if "listing_date" in instruments.columns else "list_date"
        if ld_col in instruments.columns:
            for _, row in instruments.iterrows():
                code = str(row["security_code"])
                raw_ld = row[ld_col]
                if pd.notna(raw_ld):
                    inst_map[code] = str(pd.Timestamp(raw_ld).date())

    bad_listing_syms: list[str] = []
    listing_dates: dict[str, pd.Timestamp] = {}
    for sym in used_symbols:
        ld_str = inst_map.get(sym, "")
        if not ld_str or ld_str in placeholder_set:
            bad_listing_syms.append(sym)
        else:
            listing_dates[sym] = pd.Timestamp(ld_str)

    metrics["placeholder_or_missing_listing_count"] = float(len(bad_listing_syms))
    if bad_listing_syms:
        artifacts["bad_listing_symbols"] = bad_listing_syms
        reasons.append("PLACEHOLDER_LISTING_DATE")

    # Compute stealth-cash ratio across crisis windows (2015-2020)
    max_stealth_ratio = 0.0
    window_ratios: dict[str, float] = {}
    for win in policy.crisis_windows:
        win_start = pd.Timestamp(win.start)
        win_end = pd.Timestamp(win.end)
        win_span_days = max(1.0, float((win_end - win_start).days))
        unlisted_frac_sum = 0.0
        for sym in used_symbols:
            if sym not in listing_dates:
                continue
            ld = listing_dates[sym]
            if ld > win_end:
                unlisted_frac_sum += 1.0
            elif ld > win_start:
                unlisted_frac_sum += min(1.0, float((ld - win_start).days) / win_span_days)
        ratio = unlisted_frac_sum / float(len(used_symbols))
        window_ratios[win.name] = ratio
        metrics[f"stealth_cash_ratio_{win.name}"] = ratio
        max_stealth_ratio = max(max_stealth_ratio, ratio)

    metrics["max_unlisted_stealth_cash_ratio"] = max_stealth_ratio
    artifacts["crisis_stealth_ratios"] = window_ratios

    fail_closed = bool(bad_listing_syms)
    if max_stealth_ratio > policy.max_unlisted_stealth_cash_ratio:
        eff_spliced = spliced_prices
        if eff_spliced is None and proxy_index_prices is not None and instrument_meta is not None:
            eff_spliced, splice_receipt = build_spliced_price_panel(
                prices,
                proxy_index_prices,
                dict(instrument_meta),
                config=SpliceConfig(),
            )
            artifacts["splice_receipt"] = splice_receipt
        if eff_spliced is None or run_weights_fn is None:
            if policy.require_proxy_splice:
                reasons.append("STEALTH_CASH_OR_MISSING_PROXY")
                fail_closed = True
        else:
            base_rets = _replay_daily_returns(
                weights_df, prices, cost_bps_per_side=policy.static_bench_cost_bps
            )
            spliced_w = run_weights_fn(eff_spliced, instruments, dict(base_params or {}))
            spliced_rets = _replay_daily_returns(
                spliced_w, eff_spliced, cost_bps_per_side=policy.static_bench_cost_bps
            )
            base_mdd = max_drawdown(base_rets)
            spliced_mdd = max_drawdown(spliced_rets)
            worsen = spliced_mdd - base_mdd
            metrics["base_mdd"] = base_mdd
            metrics["spliced_mdd"] = spliced_mdd
            metrics["post_splice_mdd_worsen"] = worsen
            if _breaches_max(worsen, policy.max_post_splice_mdd_worsen):
                reasons.append("POST_SPLICE_MDD_WORSENED")

    if fail_closed:
        status: GateStatus = "FAIL_CLOSED"
    elif reasons:
        status = "REJECT"
    else:
        status = "PASS"
    return CheckResult(
        gate_id="RT-2",
        status=status,
        metrics=metrics,
        reasons=tuple(reasons),
        artifacts=artifacts,
    )


def run_rt3_param_and_concentration(
    *,
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    policy: RedTeamPolicy,
    tunable_params: Sequence[ParamSpec] = (),
    base_params: Mapping[str, int | float] | None = None,
    run_weights_fn: StrategyWeightsFn | None = None,
) -> CheckResult:
    """RT-3: ±20%/±50% parameter cliff grid & Top-3/Worst-3 trade concentration."""
    reasons: list[str] = []
    metrics: dict[str, float] = {}
    artifacts: dict[str, Any] = {}

    base_rets = _replay_daily_returns(
        weights_df, prices, cost_bps_per_side=policy.static_bench_cost_bps
    )
    base_sharpe = annualized_sharpe(base_rets)
    metrics["base_sharpe"] = base_sharpe

    # 1) Parameter cliff perturbation
    if tunable_params and run_weights_fn is not None:
        base_map = {p.name: p.default for p in tunable_params}
        if base_params:
            base_map.update(dict(base_params))

        total_points = 0
        passed_points = 0
        max_neighbor_cliff = 0.0
        grid_details: list[dict[str, Any]] = []

        for spec in tunable_params:
            for factor in policy.perturbation_factors:
                p_val = spec.perturb(factor)
                trial_params = dict(base_map)
                trial_params[spec.name] = p_val
                p_w = run_weights_fn(prices, instruments, trial_params)
                p_rets = _replay_daily_returns(
                    p_w, prices, cost_bps_per_side=policy.static_bench_cost_bps
                )
                p_sharpe = annualized_sharpe(p_rets)
                p_cagr = annualized_return(p_rets)
                total_points += 1
                if p_cagr > 0.0 and p_sharpe > 0.0:
                    passed_points += 1
                if abs(factor - 1.0) <= 0.25:
                    cliff = base_sharpe - p_sharpe
                    max_neighbor_cliff = max(max_neighbor_cliff, cliff)
                grid_details.append(
                    {
                        "param": spec.name,
                        "factor": factor,
                        "value": p_val,
                        "sharpe": round(p_sharpe, 4),
                        "cagr": round(p_cagr, 4),
                    }
                )

        pass_rate = passed_points / float(max(total_points, 1))
        metrics["perturbation_pass_rate"] = pass_rate
        metrics["max_neighbor_sharpe_cliff"] = max_neighbor_cliff
        artifacts["perturbation_grid"] = grid_details

        if (
            _breaches_min(pass_rate, policy.min_perturbation_pass_rate)
            or _breaches_max(max_neighbor_cliff, policy.max_neighbor_sharpe_cliff)
        ):
            reasons.append("PARAM_CLIFF_DETECTED")
    else:
        artifacts["skipped_subchecks"] = ["param_perturbation_grid"]

    # 2) Round-trip trade concentration (Top-3 / Worst-3 & ex-Top-2)
    trades, contrib_df = extract_roundtrip_trades(weights_df, prices)
    top3 = trades[:3]
    worst3 = sorted(trades, key=lambda t: t.pnl_contrib)[:3]
    artifacts["top3_trades"] = [
        {
            "symbol": t.symbol,
            "entry_date": t.entry_date,
            "exit_date": t.exit_date,
            "holding_days": t.holding_days,
            "pnl_contrib": round(t.pnl_contrib, 6),
        }
        for t in top3
    ]
    artifacts["worst3_trades"] = [
        {
            "symbol": t.symbol,
            "entry_date": t.entry_date,
            "exit_date": t.exit_date,
            "holding_days": t.holding_days,
            "pnl_contrib": round(t.pnl_contrib, 6),
        }
        for t in worst3
    ]

    ex_stats = compute_ex_top_k_stats(
        base_rets, trades, contrib_df, top_k=policy.exclude_top_k_trades
    )
    metrics["trade_count"] = float(len(trades))
    metrics["ex_top2_ann_return"] = ex_stats["ex_top_k_ann_return"]
    metrics["ex_top2_tstat"] = ex_stats["ex_top_k_tstat"]

    if (
        _breaches_min(ex_stats["ex_top_k_ann_return"], policy.min_ex_top2_ann_return)
        or _breaches_min(ex_stats["ex_top_k_tstat"], policy.min_ex_top2_tstat)
    ):
        reasons.append("EX_TOP2_TSTAT_FAILED")

    status: GateStatus = "REJECT" if reasons else "PASS"
    return CheckResult(
        gate_id="RT-3",
        status=status,
        metrics=metrics,
        reasons=tuple(reasons),
        artifacts=artifacts,
    )


def _apply_macro_shock_to_prices(
    prices: pd.DataFrame,
    macro_bucket_map: Mapping[str, str],
    bucket_ann_drifts: Mapping[str, float],
) -> pd.DataFrame:
    """Apply deterministic annual drift shock to close/open prices of shocked macro buckets."""
    shocked = prices.copy()
    shocked["trade_date"] = normalize_shanghai_dates(shocked["trade_date"]).to_numpy()
    shocked = shocked.sort_values(["security_code", "trade_date"], kind="mergesort")

    for sym, grp_idx in shocked.groupby("security_code").groups.items():
        bucket = macro_bucket_map.get(str(sym), "")
        ann_drift = bucket_ann_drifts.get(bucket, 0.0)
        if abs(ann_drift) < 1e-12:
            continue
        daily_mult = (1.0 + ann_drift) ** (1.0 / float(TRADING_DAYS_PER_YEAR))
        steps = np.arange(len(grp_idx), dtype=np.float64)
        factors = daily_mult**steps
        for col in ("open", "close"):
            if col in shocked.columns:
                shocked.loc[grp_idx, col] = (
                    pd.to_numeric(shocked.loc[grp_idx, col], errors="coerce").to_numpy(
                        dtype=np.float64
                    )
                    * factors
                )
    return shocked


def run_rt4_macro_friction_bootstrap(
    *,
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    policy: RedTeamPolicy,
    macro_bucket_map: Mapping[str, str] | None = None,
) -> CheckResult:
    """RT-4: Macro shocks, 20bps/side friction, and 1000x20d block bootstrap tail MDD."""
    reasons: list[str] = []
    metrics: dict[str, float] = {}

    # 1) Macro shocks
    bmap = dict(macro_bucket_map or {})
    if policy.macro_shocks and not bmap and policy.strict_fail_closed:
        return CheckResult(
            gate_id="RT-4",
            status="FAIL_CLOSED",
            metrics=metrics,
            reasons=("MISSING_MACRO_BUCKET_MAP",),
        )
    for shock_name, bucket_drifts in policy.macro_shocks.items():
        shocked_px = _apply_macro_shock_to_prices(prices, bmap, bucket_drifts)
        s_rets = _replay_daily_returns(
            weights_df, shocked_px, cost_bps_per_side=policy.static_bench_cost_bps
        )
        s_sharpe = annualized_sharpe(s_rets)
        s_cagr = annualized_return(s_rets)
        metrics[f"shock_{shock_name}_sharpe"] = s_sharpe
        metrics[f"shock_{shock_name}_cagr"] = s_cagr
        if _breaches_min(s_sharpe, policy.min_macro_shock_sharpe):
            if "MACRO_SHOCK_BREACH" not in reasons:
                reasons.append("MACRO_SHOCK_BREACH")

    # 2) High-friction 20bps/side stress
    hf_rets = _replay_daily_returns(
        weights_df, prices, cost_bps_per_side=policy.high_friction_bps_per_side
    )
    hf_sharpe = annualized_sharpe(hf_rets)
    hf_cagr = annualized_return(hf_rets)
    metrics["high_friction_sharpe"] = hf_sharpe
    metrics["high_friction_cagr"] = hf_cagr
    if _breaches_min(hf_sharpe, policy.min_high_friction_sharpe):
        reasons.append("HIGH_FRICTION_BREACH")

    # 3) 1000x 20-day circular block bootstrap tail MDD
    base_rets = _replay_daily_returns(
        weights_df, prices, cost_bps_per_side=policy.static_bench_cost_bps
    )
    boot = block_bootstrap_mdd(
        base_rets,
        iterations=policy.bootstrap_iterations,
        block_days=policy.bootstrap_block_days,
        seed=policy.bootstrap_seed,
        quantiles=policy.bootstrap_quantiles,
    )
    for q, val in boot.items():
        pct = int(round(q * 100))
        metrics[f"boot{pct}_mdd"] = val
    boot95 = boot.get(0.95, 0.0)
    if _breaches_max(boot95, policy.max_boot95_mdd):
        reasons.append("BOOTSTRAP_TAIL_MDD_BREACH")

    status: GateStatus = "REJECT" if reasons else "PASS"
    return CheckResult(gate_id="RT-4", status=status, metrics=metrics, reasons=tuple(reasons))


def run_rt5_marginal_contribution(
    *,
    candidate_returns: pd.Series,
    baseline_returns: Mapping[str, pd.Series],
    market_returns: pd.Series,
    policy: RedTeamPolicy,
) -> CheckResult:
    """RT-5: 15%-25% marginal contribution into STEADY_2 / GROWTH_1 (strict 3-way conjunction)."""
    reasons: list[str] = []
    metrics: dict[str, float] = {}
    artifacts: dict[str, Any] = {"cells": []}

    missing = [b for b in policy.core_baselines if b not in baseline_returns]
    if missing:
        return CheckResult(
            gate_id="RT-5",
            status="FAIL_CLOSED",
            reasons=("MISSING_CORE_BASELINE_RETURNS",),
            artifacts={"missing_baselines": missing},
        )

    passed_cells = 0
    total_cells = 0
    calmar_failed = False
    corr_failed = False
    mdd_failed = False

    for bname in policy.core_baselines:
        base_s = baseline_returns[bname]
        aligned = pd.concat(
            [base_s.rename("base"), candidate_returns.rename("cand"), market_returns.rename("mkt")],
            axis=1,
        ).dropna()
        if len(aligned) < 30:
            return CheckResult(
                gate_id="RT-5",
                status="FAIL_CLOSED",
                reasons=("INSUFFICIENT_OVERLAP_WITH_CORE_BASELINE",),
            )
        if not np.isfinite(aligned.to_numpy(dtype=np.float64)).all():
            return CheckResult(
                gate_id="RT-5",
                status="FAIL_CLOSED",
                reasons=("NON_FINITE_RETURNS_IN_RT5",),
            )

        base_calmar = calmar_ratio(aligned["base"])
        base_corr = crisis_correlation(aligned["base"], aligned["mkt"], policy.crisis_windows)
        base_boot95 = block_bootstrap_mdd(
            aligned["base"],
            iterations=policy.bootstrap_iterations,
            block_days=policy.bootstrap_block_days,
            seed=policy.bootstrap_seed,
            quantiles=(0.95,),
        )[0.95]

        for w in policy.weight_grid:
            total_cells += 1
            blended = (1.0 - w) * aligned["base"] + w * aligned["cand"]
            blend_calmar = calmar_ratio(blended)
            blend_corr = crisis_correlation(blended, aligned["mkt"], policy.crisis_windows)
            blend_boot95 = block_bootstrap_mdd(
                blended,
                iterations=policy.bootstrap_iterations,
                block_days=policy.bootstrap_block_days,
                seed=policy.bootstrap_seed,
                quantiles=(0.95,),
            )[0.95]

            d_calmar = blend_calmar - base_calmar
            d_corr = blend_corr - base_corr
            d_boot95 = blend_boot95 - base_boot95

            ok_calmar = math.isfinite(d_calmar) and d_calmar >= policy.min_delta_calmar
            ok_corr = math.isfinite(d_corr) and d_corr <= policy.max_delta_crisis_corr
            ok_mdd = math.isfinite(d_boot95) and d_boot95 <= policy.max_delta_boot95_mdd

            if not ok_calmar:
                calmar_failed = True
            if not ok_corr:
                corr_failed = True
            if not ok_mdd:
                mdd_failed = True

            cell_pass = ok_calmar and ok_corr and ok_mdd
            if cell_pass:
                passed_cells += 1

            w_tag = int(round(w * 100))
            metrics[f"{bname}_w{w_tag}_delta_calmar"] = d_calmar
            metrics[f"{bname}_w{w_tag}_delta_crisis_corr"] = d_corr
            metrics[f"{bname}_w{w_tag}_delta_boot95_mdd"] = d_boot95
            artifacts["cells"].append(
                {
                    "baseline": bname,
                    "weight": w,
                    "delta_calmar": round(d_calmar, 6),
                    "delta_crisis_corr": round(d_corr, 6),
                    "delta_boot95_mdd": round(d_boot95, 6),
                    "passed": cell_pass,
                }
            )

    metrics["passed_cells"] = float(passed_cells)
    metrics["total_cells"] = float(total_cells)

    if calmar_failed:
        reasons.append("MARGINAL_CALMAR_DEGRADED")
    if corr_failed:
        reasons.append("NO_MARGINAL_CRISIS_DIVERSIFICATION")
    if mdd_failed:
        reasons.append("MARGINAL_BOOT95_MDD_WORSENED")

    all_passed = passed_cells == total_cells and total_cells > 0
    if policy.require_all_cells:
        status: GateStatus = "PASS" if all_passed else "REJECT"
    else:
        status = "PASS" if passed_cells > 0 else "REJECT"

    return CheckResult(
        gate_id="RT-5",
        status=status,
        metrics=metrics,
        reasons=tuple(reasons),
        artifacts=artifacts,
    )


def normalize_and_replay_candidate(
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    *,
    cost_bps_per_side: float = 5.0,
) -> pd.Series:
    """Public helper to normalize and replay candidate weights for RT-5."""
    norm = normalize_weights_frame(_to_canonical_weights_input(weights_df))
    return _replay_daily_returns(norm, prices, cost_bps_per_side=cost_bps_per_side)
