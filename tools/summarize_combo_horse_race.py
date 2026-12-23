#!/usr/bin/env python3
"""Summarize 20/60/120-day forward paper horse-race metrics across all configured COMBO portfolios.

Reads local forward state roots (``--state-root`` containing per-combo
``paper_session/4.0`` directories with ``state/portfolio/strategy_id=*/trade_date=*``
or ``portfolio/strategy_id=*/trade_date=*``, or standalone backtest directories
containing top-level ``daily_portfolio_pnl.parquet``) and outputs a Markdown
comparison table, pairwise return correlations, execution cost drift vs the
8 bps backtest baseline, and objective 60-day culling recommendations.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")


@dataclass(frozen=True)
class ComboHorseRaceRow:
    combo_id: str
    valid_sessions: int
    milestone: str
    latest_date: str
    latest_nav: float
    total_return: float
    cagr: float | None
    sharpe: float | None
    max_drawdown: float
    worst_1d: float
    job_pass_rate: float | None
    avg_cost_bps: float | None
    verdict: str


def _milestone_label(n_sessions: int) -> str:
    if n_sessions < 20:
        return "WARMUP(<20d)"
    if n_sessions < 60:
        return "WARN_20D"
    if n_sessions < 120:
        return "CULL_60D"
    return "LIVE_120D"


def _classify_verdict(
    n_sessions: int,
    sharpe: float | None,
    mdd: float,
    job_pass_rate: float | None,
    avg_cost_bps: float | None,
) -> str:
    if job_pass_rate is not None and job_pass_rate < 0.95:
        return "DATA_DEGRADED"
    if avg_cost_bps is not None and avg_cost_bps > 15.0:
        return "COST_DRIFT_WARN"
    if n_sessions < 20:
        return "INSUFFICIENT_SAMPLE"
    if n_sessions < 60:
        return "WATCH_20D" if (mdd > -0.15) else "DRAWDOWN_ALERT"
    if sharpe is not None and sharpe >= 0.80 and mdd > -0.15:
        return "KEEP_CANDIDATE"
    if sharpe is not None and sharpe < 0.30:
        return "CULL_OR_ARCHIVE"
    return "WATCH_60D"


def _opt_finite_float(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _load_nav_series_from_state(combo_dir: Path) -> tuple[pd.Series, float | None, float | None]:
    """Extract (nav_series, job_pass_rate, avg_cost_bps) from a combo state directory."""
    # Check jobs directory for PASS rate (real daily_paper.py writes job_id=*/manifest.json).
    job_pass_rate: float | None = None
    for jobs_dir in (combo_dir / "state" / "jobs", combo_dir / "jobs"):
        if not jobs_dir.exists():
            continue
        manifests = sorted(jobs_dir.glob("job_id=*/manifest.json"))
        if not manifests:
            manifests = sorted(jobs_dir.rglob("job_manifest.json"))
        if manifests:
            passed = 0
            for mf in manifests:
                try:
                    raw = json.loads(
                        mf.read_text(encoding="utf-8"),
                        parse_constant=_reject_json_constant,
                    )
                    if str(raw.get("status", "")).upper() in {"PASS", "NO_NEW_SESSION"}:
                        passed += 1
                except (OSError, ValueError, json.JSONDecodeError):
                    pass
            job_pass_rate = passed / len(manifests)
            break

    nav_points: dict[pd.Timestamp, float] = {}
    total_fees = 0.0
    total_notional = 0.0

    # Pattern 1: real paper_session/4.0 portfolio layout ONLY (never descend into state/paper/).
    portfolio_roots = [combo_dir / "state" / "portfolio", combo_dir / "portfolio"]
    found_portfolio_manifests = False
    for root in portfolio_roots:
        if not root.exists():
            continue
        settle_files = sorted(root.glob("strategy_id=*/trade_date=*/settlement_manifest.json"))
        if not settle_files:
            continue
        found_portfolio_manifests = True
        for settle_file in settle_files:
            try:
                raw = json.loads(
                    settle_file.read_text(encoding="utf-8"),
                    parse_constant=_reject_json_constant,
                )
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            settle_status = str(raw.get("settlement_status") or "").upper()
            acct_status = str(raw.get("accounting_status") or "").upper()
            timeliness = raw.get("operational_timeliness")
            # Respect ADR-019: exclude late/missed recovery sessions from valid forward sample.
            if settle_status and settle_status != "T1_SETTLED":
                continue
            if acct_status and acct_status != "PASS":
                continue
            if timeliness is not None and str(timeliness).upper() != "ON_TIME":
                continue

            pnl_path = settle_file.parent / "daily_portfolio_pnl.parquet"
            if pnl_path.exists():
                try:
                    df = pd.read_parquet(pnl_path)
                    if {"trade_date", "nav"}.issubset(df.columns):
                        for row in df.to_dict(orient="records"):
                            ts = pd.to_datetime(row.get("trade_date"), errors="coerce")
                            nav_val = _opt_finite_float(row.get("nav"))
                            if pd.notna(ts) and nav_val is not None and nav_val > 0.0:
                                nav_points[pd.Timestamp(ts).normalize()] = nav_val
                            fee_val = _opt_finite_float(row.get("explicit_fees"))
                            if fee_val is None:
                                fee_val = _opt_finite_float(row.get("total_fees"))
                            not_val = _opt_finite_float(row.get("filled_notional"))
                            if not_val is None:
                                not_val = _opt_finite_float(row.get("traded_notional"))
                            if fee_val is not None and not_val is not None:
                                total_fees += fee_val
                                total_notional += not_val
                        continue
                except Exception:
                    pass

            # Legacy flat settlement_manifest fallback (explicit is-not-None check).
            dt_str = raw.get("settlement_date") or raw.get("trade_date")
            nav_val = _opt_finite_float(raw.get("nav_after"))
            if nav_val is None:
                nav_val = _opt_finite_float(raw.get("ending_nav"))
            if nav_val is None:
                nav_val = _opt_finite_float(raw.get("nav"))
            if dt_str and nav_val is not None and nav_val > 0.0:
                ts = pd.to_datetime(dt_str, errors="coerce")
                if pd.notna(ts):
                    nav_points[pd.Timestamp(ts).normalize()] = nav_val
            fee_val = _opt_finite_float(raw.get("total_fees"))
            if fee_val is None:
                fee_val = _opt_finite_float(raw.get("fees"))
            not_val = _opt_finite_float(raw.get("traded_notional"))
            if not_val is None:
                not_val = _opt_finite_float(raw.get("turnover_notional"))
            if fee_val is not None and not_val is not None:
                total_fees += fee_val
                total_notional += not_val
        break

    # Pattern 2: standalone backtest directory top-level daily_portfolio_pnl.parquet only.
    if not found_portfolio_manifests and not nav_points:
        top_pq = combo_dir / "daily_portfolio_pnl.parquet"
        if top_pq.exists():
            try:
                df = pd.read_parquet(top_pq)
                if {"trade_date", "nav"}.issubset(df.columns):
                    for row in df.to_dict(orient="records"):
                        ts = pd.to_datetime(row.get("trade_date"), errors="coerce")
                        nav_val = _opt_finite_float(row.get("nav"))
                        if pd.notna(ts) and nav_val is not None and nav_val > 0.0:
                            nav_points[pd.Timestamp(ts).normalize()] = nav_val
                        fee_val = _opt_finite_float(row.get("explicit_fees"))
                        not_val = _opt_finite_float(row.get("filled_notional"))
                        if fee_val is not None and not_val is not None:
                            total_fees += fee_val
                            total_notional += not_val
            except Exception:
                pass

    avg_cost_bps = (total_fees / total_notional * 1e4) if total_notional > 0 else None
    if not nav_points:
        return pd.Series(dtype=float), job_pass_rate, avg_cost_bps
    ser = pd.Series(nav_points).sort_index()
    ser = ser[np.isfinite(ser) & (ser > 0.0)]
    return ser, job_pass_rate, avg_cost_bps


def evaluate_combo_states(
    state_roots: dict[str, Path],
) -> tuple[list[ComboHorseRaceRow], pd.DataFrame]:
    """Compute horse-race metrics and pairwise return correlation matrix."""
    rows: list[ComboHorseRaceRow] = []
    returns_map: dict[str, pd.Series] = {}

    for combo_id, path in sorted(state_roots.items()):
        nav, pass_rate, cost_bps = _load_nav_series_from_state(path)
        n = len(nav)
        if n == 0:
            rows.append(
                ComboHorseRaceRow(
                    combo_id=combo_id,
                    valid_sessions=0,
                    milestone=_milestone_label(0),
                    latest_date="-",
                    latest_nav=float("nan"),
                    total_return=0.0,
                    cagr=None,
                    sharpe=None,
                    max_drawdown=0.0,
                    worst_1d=0.0,
                    job_pass_rate=pass_rate,
                    avg_cost_bps=cost_bps,
                    verdict=_classify_verdict(0, None, 0.0, pass_rate, cost_bps),
                )
            )
            continue

        arr = nav.to_numpy(dtype=float)
        rets = arr[1:] / arr[:-1] - 1.0 if n > 1 else np.array([], dtype=float)
        if n > 1:
            returns_map[combo_id] = nav.pct_change(fill_method=None).dropna()
        tot_ret = float(arr[-1] / arr[0] - 1.0) if arr[0] > 0 else 0.0
        peak = np.maximum.accumulate(arr)
        mdd = float(np.min(arr / peak - 1.0)) if n > 0 else 0.0
        w1d = float(np.min(rets)) if len(rets) > 0 else 0.0

        cagr: float | None = None
        sharpe: float | None = None
        if n >= 20:
            days = (nav.index[-1] - nav.index[0]).days
            if days > 0 and arr[0] > 0 and arr[-1] > 0:
                cagr = float((arr[-1] / arr[0]) ** (365.25 / days) - 1.0)
            if len(rets) >= 10:
                sd = float(np.std(rets, ddof=1))
                sharpe = float(np.mean(rets) / sd * math.sqrt(242.0)) if sd > 1e-12 else 0.0

        verdict = _classify_verdict(n, sharpe, mdd, pass_rate, cost_bps)
        rows.append(
            ComboHorseRaceRow(
                combo_id=combo_id,
                valid_sessions=n,
                milestone=_milestone_label(n),
                latest_date=nav.index[-1].date().isoformat(),
                latest_nav=float(arr[-1]),
                total_return=tot_ret,
                cagr=cagr,
                sharpe=sharpe,
                max_drawdown=mdd,
                worst_1d=w1d,
                job_pass_rate=pass_rate,
                avg_cost_bps=cost_bps,
                verdict=verdict,
            )
        )

    corr_df = pd.DataFrame(returns_map).corr() if len(returns_map) >= 2 else pd.DataFrame()
    return rows, corr_df


def render_markdown(rows: list[ComboHorseRaceRow], corr_df: pd.DataFrame) -> str:
    """Render horse-race leaderboard and correlation matrix as Markdown."""
    lines = [
        "# ETF COMBO Forward Paper Horse-Race Summary",
        "",
        (
            "| Combo | Sessions | Milestone | Latest | Total Ret | CAGR | Sharpe "
            "| MDD | Worst 1D | Job PASS | Avg Cost | Verdict |"
        ),
        (
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: "
            "| :---: | :---: | :---: | :---: | :--- |"
        ),
    ]
    for r in rows:
        cagr_s = f"{r.cagr:+.2%}" if r.cagr is not None else "-"
        sr_s = f"{r.sharpe:.2f}" if r.sharpe is not None else "-"
        pr_s = f"{r.job_pass_rate:.1%}" if r.job_pass_rate is not None else "-"
        cb_s = f"{r.avg_cost_bps:.1f} bps" if r.avg_cost_bps is not None else "-"
        lines.append(
            f"| `{r.combo_id}` | {r.valid_sessions} | {r.milestone} | {r.latest_date} "
            f"| {r.total_return:+.2%} | {cagr_s} | {sr_s} | {r.max_drawdown:+.2%} "
            f"| {r.worst_1d:+.2%} | {pr_s} | {cb_s} | **{r.verdict}** |"
        )

    if not corr_df.empty:
        lines.extend(["", "## Pairwise Daily Return Correlations", ""])
        cols = list(corr_df.columns)
        lines.append("| Combo | " + " | ".join(f"`{c}`" for c in cols) + " |")
        lines.append("| :--- | " + " | ".join(":---:" for _ in cols) + " |")
        for idx, row_s in corr_df.iterrows():
            vals = " | ".join(f"{float(row_s[c]):.3f}" if pd.notna(row_s[c]) else "-" for c in cols)
            lines.append(f"| `{idx}` | {vals} |")

    return "\n".join(lines) + "\n"


def discover_combo_dirs(root: Path) -> dict[str, Path]:
    """Discover combo state directories under ``root``."""
    found: dict[str, Path] = {}
    if not root.exists():
        return found
    for child in sorted(root.iterdir()):
        if child.is_dir() and not child.name.startswith("."):
            found[child.name] = child
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize ETF combo forward paper horse-race.")
    parser.add_argument(
        "--state-root",
        type=Path,
        required=True,
        help="Parent directory containing per-combo state/backtest subdirectories.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional Markdown output file path (prints to stdout if omitted).",
    )
    args = parser.parse_args(argv)
    combos = discover_combo_dirs(args.state_root)
    rows, corr_df = evaluate_combo_states(combos)
    md = render_markdown(rows, corr_df)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(md, encoding="utf-8")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
