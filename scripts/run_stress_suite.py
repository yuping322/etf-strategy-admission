"""Standard 4-Gate Stress-Test Suite CLI for etf-strategy-admission.

Gates supported:
1. ``single-regimes``: Long-horizon (e.g. 12Y 2015-2026) 6-regime cross-cycle backtest.
2. ``expand-50etf``: Out-of-pool generalization test against ``stress_expanded_50etf_pool``.
3. ``cost-stress``: High-friction cost stress test (e.g. 20 bps/side vs 6 bps baseline).
4. ``portfolio-bootstrap``: Multi-strategy portfolio combination + crisis-regime correlation +
   stationary/block bootstrap tail-MDD risk distribution (1,000 trials).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

DEFAULT_REGIMES: list[tuple[str, str, str]] = [
    ("2015_2016", "2015-01-01", "2016-12-31"),
    ("2017_2018", "2017-01-01", "2018-12-31"),
    ("2019_2021", "2019-01-01", "2021-12-31"),
    ("2022", "2022-01-01", "2022-12-31"),
    ("2023_2024", "2023-01-01", "2024-12-31"),
    ("2025_2026", "2025-01-01", "2026-12-14"),
]


def compute_window_metrics(nav_series: pd.Series, start: str, end: str) -> dict[str, float]:
    """Compute return, CAGR, Sharpe, MDD, and Calmar over a date slice."""
    sub = nav_series.loc[start:end].dropna()
    if len(sub) < 15:
        return {"n": int(len(sub)), "tot": 0.0, "cagr": 0.0, "sr": 0.0, "mdd": 0.0, "calmar": 0.0}
    vals = sub.to_numpy(dtype=float)
    tot = float(vals[-1] / vals[0] - 1.0)
    years = max((sub.index[-1] - sub.index[0]).days / 365.25, 1e-6)
    cagr = float((1.0 + tot) ** (1.0 / years) - 1.0) if (1.0 + tot) > 0 else -1.0
    rets = sub.pct_change(fill_method=None).dropna()
    vol = float(rets.std(ddof=1) * np.sqrt(252.0)) if len(rets) > 2 else 0.0
    sr = float((rets.mean() * 252.0) / vol) if vol > 1e-9 else 0.0
    peak = np.maximum.accumulate(vals)
    mdd = float(np.min(vals / peak - 1.0))
    calmar = float(cagr / abs(mdd)) if abs(mdd) > 1e-6 else 0.0
    return {
        "n": int(len(sub)),
        "tot": round(tot, 6),
        "cagr": round(cagr, 6),
        "sr": round(sr, 4),
        "mdd": round(mdd, 6),
        "calmar": round(calmar, 4),
    }


def block_bootstrap_tail_risk(
    daily_returns: pd.Series,
    *,
    n_trials: int = 1000,
    block_size: int = 20,
    horizon_days: int | None = None,
    seed: int = 42,
) -> dict[str, float]:
    """Circular block bootstrap estimating tail MDD and Sharpe quantiles."""
    rets = daily_returns.dropna().to_numpy(dtype=float)
    n = len(rets)
    if n < max(block_size * 2, 40):
        return {
            "n_trials": 0,
            "mdd_p50": 0.0,
            "mdd_p95": 0.0,
            "mdd_p99": 0.0,
            "cagr_p05": 0.0,
            "sr_p05": 0.0,
        }
    h = int(horizon_days or n)
    n_blocks = int(np.ceil(h / block_size))
    rng = np.random.default_rng(seed)

    mdds = np.empty(n_trials, dtype=float)
    cagrs = np.empty(n_trials, dtype=float)
    sharpes = np.empty(n_trials, dtype=float)
    offsets = np.arange(block_size, dtype=int)

    for k in range(n_trials):
        starts = rng.integers(0, n, size=n_blocks)
        idx = (starts[:, None] + offsets[None, :]).ravel()[:h] % n
        sample = rets[idx]
        nav = np.cumprod(1.0 + sample)
        peak = np.maximum.accumulate(nav)
        mdds[k] = float(np.min(nav / peak - 1.0))
        yrs = max(h / 252.0, 1e-6)
        cagrs[k] = float(nav[-1] ** (1.0 / yrs) - 1.0) if nav[-1] > 0 else -1.0
        vol = float(np.std(sample, ddof=1) * np.sqrt(252.0))
        sharpes[k] = float((np.mean(sample) * 252.0) / vol) if vol > 1e-9 else 0.0

    return {
        "n_trials": int(n_trials),
        "block_size": int(block_size),
        "horizon_days": int(h),
        "mdd_p50": round(float(np.percentile(mdds, 50)), 5),
        "mdd_p95": round(float(np.percentile(mdds, 5)), 5),  # worst 5% tail
        "mdd_p99": round(float(np.percentile(mdds, 1)), 5),  # worst 1% tail
        "cagr_p05": round(float(np.percentile(cagrs, 5)), 5),
        "cagr_p50": round(float(np.percentile(cagrs, 50)), 5),
        "sr_p05": round(float(np.percentile(sharpes, 5)), 4),
        "sr_p50": round(float(np.percentile(sharpes, 50)), 4),
    }


def combine_strategy_navs(
    nav_map: dict[str, pd.Series],
    weights: dict[str, float],
    *,
    rebalance_freq: str = "M",
) -> dict[str, Any]:
    """Combine aligned daily NAV curves with periodic rebalancing and crisis diagnostics."""
    df_nav = pd.DataFrame(nav_map).sort_index().ffill().dropna()
    rets = df_nav.pct_change(fill_method=None).dropna()
    cols = [c for c in weights if c in rets.columns and weights[c] > 0]
    w_vec = np.array([weights[c] for c in cols], dtype=float)
    w_vec = w_vec / w_vec.sum()

    # Periodic rebalance simulation across strategies
    cur_w = w_vec.copy()
    port_rets = np.empty(len(rets), dtype=float)
    dates = rets.index
    r_mat = rets[cols].to_numpy(dtype=float)
    prev_period = None
    for i in range(len(dates)):
        dt = dates[i]
        period_key = (
            (dt.year, dt.month) if rebalance_freq == "M" else (dt.year, dt.isocalendar().week)
        )
        if prev_period is not None and period_key != prev_period:
            cur_w = w_vec.copy()
        prev_period = period_key
        day_r = float(np.dot(cur_w, r_mat[i]))
        port_rets[i] = day_r
        grown = cur_w * (1.0 + r_mat[i])
        s = float(grown.sum())
        cur_w = grown / s if s > 1e-12 else w_vec.copy()

    port_ret_s = pd.Series(port_rets, index=dates, name="portfolio_return")
    port_nav_s = (1.0 + port_ret_s).cumprod()
    full_stats = compute_window_metrics(port_nav_s, str(dates[0].date()), str(dates[-1].date()))
    regimes = {name: compute_window_metrics(port_nav_s, s, e) for name, s, e in DEFAULT_REGIMES}

    # Crisis vs full-period pairwise correlations
    full_corr = rets[cols].corr().round(3).to_dict()
    crisis_mask = (
        ((rets.index >= "2015-06-01") & (rets.index <= "2016-02-29"))
        | ((rets.index >= "2020-02-01") & (rets.index <= "2020-04-30"))
        | ((rets.index >= "2022-01-01") & (rets.index <= "2022-12-31"))
    )
    crisis_corr = (
        rets.loc[crisis_mask, cols].corr().round(3).to_dict() if crisis_mask.sum() > 20 else {}
    )
    bootstrap = block_bootstrap_tail_risk(port_ret_s, n_trials=1000, block_size=20)
    return {
        "weights": {c: round(float(w), 4) for c, w in zip(cols, w_vec, strict=True)},
        "start": str(dates[0].date()),
        "end": str(dates[-1].date()),
        "full": full_stats,
        "regimes": regimes,
        "full_corr": full_corr,
        "crisis_corr": crisis_corr,
        "bootstrap_1000": bootstrap,
    }


def _run_single_eval(task: dict[str, Any]) -> dict[str, Any]:
    from etf_strategy_admission.config import load_config
    from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
    from etf_strategy_admission.runner import evaluate_config
    from etf_strategy_admission.runner_support import fixture_registry

    sid = str(task["strategy_id"])
    ver = str(task["version"])
    pid = str(task["profile_id"])
    tag = str(task["tag"])
    start = str(task["start"])
    end = str(task["end"])
    bundle = Path(str(task["bundle"]))
    out_root = Path(str(task["out_root"]))
    uni_path = str(task["uni_path"])
    slippage_bps = float(task.get("slippage_bps", 2.0))
    impact_bps = float(task.get("impact_bps", 0.0))
    drift_threshold = float(task.get("drift_threshold", 0.0))

    run_id = f"stress_{tag}"
    for d in [out_root / "runs" / run_id, out_root / "runs" / ".staging" / run_id]:
        if d.exists():
            shutil.rmtree(d)

    cfg = {
        "schema_version": "etf_admission_config/1.0",
        "run": {
            "run_id": run_id,
            "mode": "admission",
            "start": start,
            "end": end,
            "as_of": f"{end} 20:30:00+08:00",
        },
        "strategies": [
            {
                "strategy_id": sid,
                "version": ver,
                "profile_id": pid,
                "allocation": 1.0,
                "enabled": True,
                "required": True,
                "run_state": "ACTIVE",
            }
        ],
        "evaluation": {
            "benchmark_id": "etf_composite_benchmark_v1",
            "primary_scenario": "stress_v1",
            "periods": {"validation": [start, "2024-12-31"], "lockbox": ["2025-01-01", end]},
            "scenarios": [
                {
                    "allow_renormalize_after_reject": False,
                    "allow_stale_underlying": False,
                    "auto_size_down_for_fees": True,
                    "cash_buffer": 0.0,
                    "commission_rate": 0.0003,
                    "drift_threshold": drift_threshold,
                    "exchange_fee_rate": 0.0001,
                    "execution_model": "next_open",
                    "impact_bps": impact_bps,
                    "lot_size": 100,
                    "max_abs_premium_discount_bps": None,
                    "min_trade_notional": 10000.0,
                    "participation_rate": 0.02,
                    "policy_id": "etf_execution_policy",
                    "policy_version": "1.0",
                    "premium_discount_bps": 0.0,
                    "scenario_id": "stress_v1",
                    "scenario_role": "primary",
                    "slippage_bps": slippage_bps,
                    "tax_rate": 0.0,
                }
            ],
        },
        "data": {
            "strict": True,
            "require_bundle_manifest": True,
            "universe_memberships_path": uni_path,
        },
        "outputs": {"root": str(out_root / "runs")},
        "decision": {
            "rule_set": "etf_admission_rules_v1",
            "lockbox_available": False,
            "fail_closed": True,
        },
    }
    cfg_dir = out_root / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / f"{run_id}.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    t0 = time.perf_counter()
    try:
        rd = evaluate_config(
            load_config(cfg_path),
            project_root=REPO_ROOT,
            provider=ParquetETFProvider(bundle),
            registry=fixture_registry(REPO_ROOT),
        )
        b = pd.read_csv(rd / "review_single_strategy_board.csv").iloc[0]
        pnl = pd.read_parquet(rd / "strategies" / sid / "daily_portfolio_pnl.parquet")
        pnl["trade_date"] = pd.to_datetime(pnl["trade_date"])
        pnl = pnl.sort_values("trade_date").set_index("trade_date")
        years = max((pnl.index[-1] - pnl.index[0]).days / 365.25, 1e-6)
        nav_s = pnl["nav"]
        return {
            "tag": tag,
            "strategy_id": sid,
            "version": ver,
            "profile_id": pid,
            "status": "OK",
            "elapsed_s": round(time.perf_counter() - t0, 1),
            "cost_bps_side": round(4.0 + slippage_bps + impact_bps, 1),
            "drift_threshold": drift_threshold,
            "n_days": int(b["n_observations"]),
            "tot": round(float(b["total_return"]), 6),
            "cagr": round(float(b["annual_return"]), 6),
            "vol": round(float(b["annual_volatility"]), 6),
            "sr": round(float(b["sharpe"]), 4),
            "mdd": round(float(b["max_drawdown"]), 6),
            "calmar": round(float(b["calmar"]), 4),
            "ann_to": round(float(b["turnover"]) / years, 2),
            "cash": round(float(b["mean_cash_weight"]), 4),
            "regimes": {
                name: compute_window_metrics(nav_s, s, e) for name, s, e in DEFAULT_REGIMES
            },
            "run_dir": str(rd),
        }
    except Exception as exc:
        return {
            "tag": tag,
            "strategy_id": sid,
            "status": f"ERROR: {exc}",
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Standard 4-gate stress-test suite for ETF strategies."
    )
    ap.add_argument(
        "--mode", required=True, choices=["single-regimes", "expand-50etf", "cost-stress"]
    )
    ap.add_argument(
        "--bundle", required=True, type=Path, help="Path to verified clean ETF parquet bundle"
    )
    ap.add_argument(
        "--out-root", required=True, type=Path, help="Directory for stress-test outputs"
    )
    ap.add_argument(
        "--specs", required=True, nargs="+", help="Strategy specs: strategy_id:version:profile_id"
    )
    ap.add_argument("--start", default="2015-01-01")
    ap.add_argument("--end", default="2026-12-14")
    ap.add_argument("--slippage-bps", type=float, default=2.0)
    ap.add_argument("--impact-bps", type=float, default=0.0)
    ap.add_argument("--drift-threshold", type=float, default=0.0)
    ap.add_argument("--workers", type=int, default=2)
    args = ap.parse_args()

    args.out_root.mkdir(parents=True, exist_ok=True)
    uni_src = yaml.safe_load(
        (REPO_ROOT / "config/universe_memberships.yaml").read_text(encoding="utf-8")
    )
    for u in (uni_src.get("universes") or {}).values():
        u["effective_from"] = "2014-01-02"
    if args.mode == "expand-50etf":
        all_50 = list(uni_src["universes"]["stress_expanded_50etf_pool"]["tradable_codes"])
        for u in uni_src["universes"].values():
            u["tradable_codes"] = all_50
    uni_tmp = args.out_root / f"universe_{args.mode}.yaml"
    uni_tmp.write_text(yaml.safe_dump(uni_src, sort_keys=False), encoding="utf-8")

    slip = 10.0 if args.mode == "cost-stress" else args.slippage_bps
    imp = 6.0 if args.mode == "cost-stress" else args.impact_bps
    tasks = []
    for raw_spec in args.specs:
        sid, ver, pid = raw_spec.split(":")
        tasks.append(
            {
                "tag": f"{args.mode}_{sid}_{pid}",
                "strategy_id": sid,
                "version": ver,
                "profile_id": pid,
                "start": args.start,
                "end": args.end,
                "bundle": str(args.bundle),
                "out_root": str(args.out_root),
                "uni_path": str(uni_tmp),
                "slippage_bps": slip,
                "impact_bps": imp,
                "drift_threshold": args.drift_threshold,
            }
        )

    results = []
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        for fut in as_completed([ex.submit(_run_single_eval, t) for t in tasks]):
            res = fut.result()
            results.append(res)
            if res["status"] == "OK":
                print(
                    f"{res['strategy_id']:26s} | {args.mode:14s} | "
                    f"CAGR {res['cagr'] * 100:+6.2f}% | SR {res['sr']:5.2f} | "
                    f"MDD {res['mdd'] * 100:+6.2f}% | TO {res['ann_to']:4.1f}x | "
                    f"{res['elapsed_s']}s",
                    flush=True,
                )
            else:
                print(f"{res['strategy_id']:26s} | {res['status']}", flush=True)

    out_json = args.out_root / f"{args.mode}_summary.json"
    out_json.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved {len(results)} results to {out_json}")


if __name__ == "__main__":
    main()
