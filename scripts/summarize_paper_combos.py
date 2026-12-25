#!/usr/bin/env python3
"""Cross-combo review dashboard for native ``run_portfolio_backtest`` runs.

Reads per-combo daily NAV & holdings tables from native portfolio backtest
directories (``daily_portfolio_pnl.parquet`` + ``holdings.parquet``).
For live forward paper state roots (``paper-state/combo-*`` / ``paper_session/4.0``),
use ``tools/summarize_combo_horse_race.py``.

Outputs a unified Markdown summary (CAGR, Sharpe, MaxDD, Calmar, Asset-Class
Weight Decomposition, Entry-Date Underwater Distribution) plus a strict
machine-readable JSON report (``combo_review_dashboard/1.0``).
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")

DEFAULT_CATALOG_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "instrument_catalog.yaml"
)


def _classify_sleeve(
    sleeve: str,
    product_type: str = "",
    *,
    cash_equivalent: bool = False,
    cross_border: bool = False,
) -> str:
    if cash_equivalent:
        return "cash_mmf"
    pt = (product_type or "").strip().lower()
    sl = (sleeve or "").strip().lower()
    if cross_border or pt == "cross_border":
        return "qdii_global"
    if pt == "commodity" or sl == "commodity":
        return "commodity_gold"
    if pt == "bond" or sl == "defensive":
        return "bond"
    combined = f"{sl} {pt}".strip()
    if any(k in combined for k in ("cash", "mmf", "money")):
        return "cash_mmf"
    if any(k in combined for k in ("bond", "rate", "treasury", "fixed", "credit", "convertible")):
        return "bond"
    if any(k in combined for k in ("gold", "cta", "energy", "metal")):
        return "commodity_gold"
    if any(k in combined for k in ("qdii", "global", "overseas", "nasdaq", "sp500")):
        return "qdii_global"
    return "a_equity"


def load_sleeve_map(catalog_path: Path | None) -> dict[str, str]:
    if catalog_path is None or not catalog_path.exists():
        return {}
    raw = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    insts = raw.get("instruments", {})
    out: dict[str, str] = {}
    if isinstance(insts, dict):
        for code, meta in insts.items():
            if isinstance(meta, dict):
                out[str(code)] = _classify_sleeve(
                    str(meta.get("sleeve", "")),
                    str(meta.get("product_type", "")),
                    cash_equivalent=bool(meta.get("cash_equivalent", False)),
                    cross_border=bool(meta.get("cross_border", False)),
                )
    return out


def compute_nav_metrics(nav: pd.Series, *, ann_turnover: float | None = None) -> dict[str, Any]:
    s = pd.to_numeric(nav, errors="coerce").dropna().sort_index()
    s = s[np.isfinite(s) & (s > 0.0)]
    if len(s) < 2:
        return {
            "start_date": str(s.index[0].date()) if len(s) == 1 else None,
            "end_date": str(s.index[-1].date()) if len(s) == 1 else None,
            "days": int(len(s)),
            "total_return": None,
            "cagr": None,
            "sharpe": None,
            "mdd": None,
            "calmar": None,
            "ann_turnover": ann_turnover,
            "max_uw_yrs": None,
            "prob_uw_gt2y": None,
            "prob_uw_gt3y": None,
            "win_rate_3y": None,
            "worst_3y_ret": None,
        }
    s = s / float(s.iloc[0])
    rets = s.pct_change(fill_method=None).dropna()
    yrs = max(len(rets) / 242.0, 1e-6)
    cagr = float(s.iloc[-1] ** (1.0 / yrs) - 1.0)
    vol = float(rets.std(ddof=1) * np.sqrt(242.0)) if len(rets) > 1 else 0.0
    sharpe = float((rets.mean() * 242.0) / vol) if vol > 1e-12 else 0.0
    mdd = float((s / s.cummax() - 1.0).min())
    calmar = float(cagr / abs(mdd)) if mdd < -1e-9 else 0.0

    # Entry-date underwater distribution (entries with >= 180d future horizon, else all entries).
    vals = s.to_numpy(dtype=float)
    dates = s.index
    max_entry_date = dates[-1] - pd.Timedelta(days=180)
    entry_idxs = np.where(dates <= max_entry_date)[0]
    if len(entry_idxs) == 0:
        entry_idxs = np.arange(max(1, len(vals) - 1))
    uw_yrs: list[float] = []
    ret_3y: list[float] = []
    for i in entry_idxs:
        below = np.where(vals[i + 1 :] < vals[i])[0]
        if len(below) == 0:
            uw_yrs.append(0.0)
        else:
            last_below = i + 1 + int(below[-1])
            uw_yrs.append(float((dates[last_below] - dates[i]).days) / 365.25)
        if i + 726 < len(vals):
            ret_3y.append(float(vals[i + 726] / vals[i] - 1.0))

    uw_arr = np.asarray(uw_yrs, dtype=float)
    r3_arr = np.asarray(ret_3y, dtype=float) if ret_3y else None
    return {
        "start_date": str(dates[0].date()),
        "end_date": str(dates[-1].date()),
        "days": int(len(s)),
        "total_return": float(s.iloc[-1] - 1.0),
        "cagr": cagr,
        "sharpe": sharpe,
        "mdd": mdd,
        "calmar": calmar,
        "ann_turnover": ann_turnover,
        "max_uw_yrs": float(uw_arr.max()) if len(uw_arr) else 0.0,
        "prob_uw_gt2y": float((uw_arr > 2.0).mean()) if len(uw_arr) else 0.0,
        "prob_uw_gt3y": float((uw_arr > 3.0).mean()) if len(uw_arr) else 0.0,
        "win_rate_3y": (
            float((r3_arr > 0.0).mean()) if r3_arr is not None and len(r3_arr) else None
        ),
        "worst_3y_ret": float(r3_arr.min()) if r3_arr is not None and len(r3_arr) else None,
    }


def compute_asset_mix(
    holdings_path: Path,
    pnl_df: pd.DataFrame,
    sleeve_map: dict[str, str],
) -> dict[str, float]:
    buckets = {
        "a_equity": 0.0,
        "qdii_global": 0.0,
        "commodity_gold": 0.0,
        "bond": 0.0,
        "cash_mmf": 0.0,
    }
    if not holdings_path.exists():
        if not pnl_df.empty:
            buckets["cash_mmf"] = 1.0
        return buckets
    h = (
        pd.read_parquet(holdings_path)
        if holdings_path.suffix == ".parquet"
        else pd.read_csv(holdings_path, dtype={"security_code": str})
    )
    if h.empty or "security_code" not in h.columns:
        if not pnl_df.empty:
            buckets["cash_mmf"] = 1.0
        return buckets
    w_col = next((c for c in ("weight", "actual_weight", "market_value") if c in h.columns), None)
    if w_col is None:
        return buckets
    work = h.copy()
    if w_col == "market_value" and "trade_date" in work.columns and "nav" in pnl_df.columns:
        nav_map = pnl_df.set_index(pd.to_datetime(pnl_df["trade_date"]))["nav"].to_dict()
        work["_nav"] = pd.to_datetime(work["trade_date"]).map(nav_map)
        mv = pd.to_numeric(work["market_value"], errors="coerce")
        nv = pd.to_numeric(work["_nav"], errors="coerce").replace(0.0, np.nan)
        work["_w"] = mv / nv
    else:
        work["_w"] = pd.to_numeric(work[w_col], errors="coerce")
    work["_bucket"] = work["security_code"].astype(str).map(lambda c: sleeve_map.get(c, "a_equity"))
    if "trade_date" in work.columns:
        work["_td"] = pd.to_datetime(work["trade_date"]).dt.normalize()
        daily_b = work.groupby(["_td", "_bucket"])["_w"].sum().unstack(fill_value=0.0)
        if "trade_date" in pnl_df.columns and not pnl_df.empty:
            all_dates = pd.DatetimeIndex(
                sorted(pd.to_datetime(pnl_df["trade_date"]).dt.normalize().unique())
            )
            daily_b = daily_b.reindex(all_dates, fill_value=0.0)
        for col in buckets:
            if col in daily_b.columns:
                buckets[col] = float(daily_b[col].mean())
        total_invested = sum(buckets.values())
        buckets["cash_mmf"] += max(0.0, 1.0 - total_invested)
    return {k: round(v, 4) for k, v in buckets.items()}


def discover_combo_runs(root: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for pnl in sorted(root.glob("*/daily_portfolio_pnl.parquet")):
        found.append((pnl.parent.name, pnl.parent))
    return found


def build_dashboard(root: Path, *, catalog_path: Path | None = None) -> dict[str, Any]:
    sleeve_map = load_sleeve_map(catalog_path)
    combos = discover_combo_runs(root)
    rows: list[dict[str, Any]] = []
    nav_series: dict[str, pd.Series] = {}

    for name, run_dir in combos:
        pnl = pd.read_parquet(run_dir / "daily_portfolio_pnl.parquet")
        if pnl.empty or not {"trade_date", "nav"}.issubset(pnl.columns):
            continue
        s = pd.Series(
            pd.to_numeric(pnl["nav"], errors="coerce").to_numpy(dtype=float),
            index=pd.to_datetime(pnl["trade_date"]),
        ).sort_index()
        s_valid = s.dropna()
        s_valid = s_valid[np.isfinite(s_valid) & (s_valid > 0.0)]
        if not s_valid.empty:
            nav_series[name] = s_valid / float(s_valid.iloc[0])
        yrs = max((len(s_valid) - 1) / 242.0, 1e-6) if len(s_valid) > 1 else 0.0
        ann_to = (
            float(pnl["gross_turnover"].astype(float).sum() / yrs)
            if "gross_turnover" in pnl.columns and yrs > 0.0
            else None
        )
        m = compute_nav_metrics(s, ann_turnover=ann_to)
        m["combo"] = name
        m["asset_mix"] = compute_asset_mix(run_dir / "holdings.parquet", pnl, sleeve_map)
        res_p = run_dir / "result.json"
        if res_p.exists():
            rj = json.loads(res_p.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
            m["breach_count"] = int(rj.get("breach_count", 0))
            m["fee_savings"] = float(rj.get("fee_savings", 0.0))
        rows.append(m)

    corr_dict: dict[str, dict[str, float | None]] = {}
    if len(nav_series) >= 2:
        ret_df = pd.DataFrame(
            {k: v.pct_change(fill_method=None) for k, v in nav_series.items()}
        ).dropna(how="all")
        corr = ret_df.corr().round(3)
        corr_dict = {
            str(r): {
                str(c): (
                    float(corr.loc[r, c])
                    if pd.notna(corr.loc[r, c]) and math.isfinite(float(corr.loc[r, c]))
                    else None
                )
                for c in corr.columns
            }
            for r in corr.index
        }

    return {
        "schema_version": "combo_review_dashboard/1.0",
        "combos": rows,
        "correlation_matrix": corr_dict,
    }


def _fmt_pct(val: Any, digits: int = 2) -> str:
    if val is None or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        return "-"
    return f"{float(val) * 100:.{digits}f}%"


def _fmt_num(val: Any, digits: int = 2, suffix: str = "") -> str:
    if val is None or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        return "-"
    return f"{float(val):.{digits}f}{suffix}"


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Multi-Combo Review Dashboard",
        "",
        (
            "| Combo | CAGR | Sharpe | MaxDD | Calmar | Turnover | MaxUW "
            "| >3y UW | 3y Win | Bond+Cash% | Breach |"
        ),
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in report.get("combos", []):
        mix = r.get("asset_mix") or {}
        def_pct = (float(mix.get("bond", 0.0)) + float(mix.get("cash_mmf", 0.0))) * 100.0
        to_str = _fmt_num(r.get("ann_turnover"), 2, "x")
        lines.append(
            f"| `{r['combo']}` | {_fmt_pct(r.get('cagr'), 2)} | {_fmt_num(r.get('sharpe'), 3)} "
            f"| {_fmt_pct(r.get('mdd'), 2)} | {_fmt_num(r.get('calmar'), 2)} | {to_str} "
            f"| {_fmt_num(r.get('max_uw_yrs'), 2, 'y')} | {_fmt_pct(r.get('prob_uw_gt3y'), 1)} "
            f"| {_fmt_pct(r.get('win_rate_3y'), 1)} | {def_pct:.1f}% | {r.get('breach_count', 0)} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Summarize native multi-combo portfolio backtest performance."
    )
    parser.add_argument(
        "--runs-root",
        type=Path,
        required=True,
        help="Directory containing per-combo backtest subdirectories.",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        default=DEFAULT_CATALOG_PATH,
        help="Instrument catalog YAML.",
    )
    parser.add_argument("--output-md", type=Path, default=None, help="Optional Markdown path.")
    parser.add_argument("--output-json", type=Path, default=None, help="Optional JSON path.")
    args = parser.parse_args()

    report = build_dashboard(args.runs_root, catalog_path=args.catalog)
    md = render_markdown(report)
    print(md)
    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(md, encoding="utf-8")
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(
            json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
