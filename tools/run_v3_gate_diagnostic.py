#!/usr/bin/env python3
"""Standalone, read-only diagnostic CLI for ETF Strategy Admission v3 gates (G1-G4).

Evaluates candidate strategies against the frozen core engine basket using
``etf_strategy_admission.review.gates_v3`` and emits:
  - a structured JSON certificate ledger (``--output-json``), and
  - a concise Markdown diagnostic report (``--output-md``).

Use ``--self-check`` to run an end-to-end deterministic verification on synthetic
fixtures exercising all four real G1-G4 engines without external data bundles.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from etf_strategy_admission.review.gates_v3 import (  # noqa: E402
    AdmissionV3Certificate,
    evaluate_admission_v3,
    load_v3_rules,
)

DEFAULT_RULES_PATH = ROOT / "config" / "etf_decision_rules" / "3.0" / "rules.yaml"
DEFAULT_CATALOG_PATH = ROOT / "config" / "instrument_catalog.yaml"
DEFAULT_BUCKETS_PATH = ROOT / "config" / "instrument_macro_buckets.yaml"

SCHEMA_VERSION = "v3_gate_diagnostic/1.0"
_RETURN_STEMS = ("daily_returns", "daily_portfolio_pnl", "daily", "returns", "pnl")
_HOLDINGS_STEMS = ("holdings", "positions", "weights", "daily_holdings")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_frame(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".parquet":
        return pd.read_parquet(path)
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path)
    raise ValueError(f"Unsupported file format: {path}")


def _load_bucket_and_clone_maps(
    catalog_path: Path,
    buckets_path: Path,
) -> tuple[dict[str, str], dict[str, str]]:
    bucket_map: dict[str, str] = {}
    clone_map: dict[str, str] = {}

    if buckets_path.is_file():
        raw_b = yaml.safe_load(buckets_path.read_text(encoding="utf-8")) or {}
        instruments = raw_b.get("instruments", raw_b) if isinstance(raw_b, dict) else {}
        if isinstance(instruments, dict):
            for sym, entry in instruments.items():
                if isinstance(entry, dict) and "macro_bucket" in entry:
                    bucket_map[str(sym)] = str(entry["macro_bucket"])
                elif isinstance(entry, str):
                    bucket_map[str(sym)] = entry

    if catalog_path.is_file():
        raw_c = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
        instruments = raw_c.get("instruments", {}) if isinstance(raw_c, dict) else {}
        if isinstance(instruments, dict):
            for sym, entry in instruments.items():
                if isinstance(entry, dict) and entry.get("clone_group_id"):
                    clone_map[str(sym)] = str(entry["clone_group_id"])

    return bucket_map, clone_map


def _find_first(directory: Path, stems: tuple[str, ...]) -> Path | None:
    for stem in stems:
        for ext in (".parquet", ".csv"):
            candidate = directory / f"{stem}{ext}"
            if candidate.is_file():
                return candidate
    return None


def _discover_ledgers(ledgers_dir: Path) -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    if not ledgers_dir.is_dir():
        raise FileNotFoundError(f"Ledgers directory not found: {ledgers_dir}")
    out: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
    for child in sorted(ledgers_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        ret_path = _find_first(child, _RETURN_STEMS)
        if ret_path is None:
            continue
        hold_path = _find_first(child, _HOLDINGS_STEMS)
        daily = _read_frame(ret_path)
        holdings = _read_frame(hold_path) if hold_path is not None else pd.DataFrame()
        out[child.name] = (daily, holdings)
    return out


def _run_self_check_fixtures(
    v3_rules: dict[str, Any],
) -> list[AdmissionV3Certificate]:
    """Run deterministic synthetic candidates through the real G1-G4 v3 pipeline."""
    rng = np.random.default_rng(20261221)
    dates = pd.bdate_range("2015-01-05", "2024-12-31")
    n = len(dates)

    # Asset universe returns for LOAO and portfolio synthesis
    r_bond = rng.normal(0.00018, 0.0022, size=n)
    r_gold = rng.normal(0.00030, 0.0075, size=n)
    r_us = rng.normal(0.00045, 0.0110, size=n)
    r_cmdty = rng.normal(0.00045, 0.0085, size=n)
    r_cn_eq = rng.normal(0.00040, 0.0105, size=n)
    r_cash = np.full(n, 0.018 / 252.0)

    # Inject a realistic 2015 crash on small-cap equity to test G1
    crash_mask = (dates >= pd.Timestamp("2015-06-12")) & (dates <= pd.Timestamp("2016-01-29"))
    r_small_crash = rng.normal(0.00025, 0.012, size=n)
    r_small_crash[crash_mask] = -0.0055

    asset_returns = pd.DataFrame(
        {
            "511010.SH": r_bond,
            "518880.SH": r_gold,
            "513100.SH": r_us,
            "159980.SZ": r_cmdty,
            "510300.SH": r_cn_eq,
            "512100.SH": r_small_crash,
            "511880.SH": r_cash,
        },
        index=dates,
    )
    bucket_map = {
        "511010.SH": "CN_LONG_BOND",
        "518880.SH": "GOLD",
        "513100.SH": "US_CROSS_BORDER",
        "159980.SZ": "COMMODITY_NON_GOLD",
        "510300.SH": "CN_EQUITY_BROAD",
        "512100.SH": "CN_EQUITY_SMALL",
        "511880.SH": "CN_CASH_SHORT_BOND",
    }
    clone_map = {
        "511010.SH": "TREASURY_5Y",
        "518880.SH": "GOLD",
        "513100.SH": "NASDAQ100",
        "159980.SZ": "NONFERROUS_FUTURES",
        "510300.SH": "CSI300",
        "512100.SH": "CSI1000",
        "511880.SH": "MONEY_MARKET",
    }

    def _const_holdings(weights: dict[str, float]) -> pd.DataFrame:
        rows = []
        for sym, w in weights.items():
            rows.append(
                pd.DataFrame({"trade_date": dates, "security_code": sym, "actual_weight": float(w)})
            )
        return pd.concat(rows, ignore_index=True)

    # Core engine 1: CGB + Gold defensive
    core1_ret = 0.70 * r_bond + 0.30 * r_gold
    core1_daily = pd.DataFrame({"trade_date": dates, "net_return": core1_ret})
    core1_hold = _const_holdings({"511010.SH": 0.70, "518880.SH": 0.30})

    # Core engine 2: US + CN equity trend
    core2_ret = 0.50 * r_us + 0.50 * r_cn_eq
    core2_daily = pd.DataFrame({"trade_date": dates, "net_return": core2_ret})
    core2_hold = _const_holdings({"513100.SH": 0.50, "510300.SH": 0.50})

    core_daily_by_id = {"core_defensive": core1_daily, "core_equity": core2_daily}
    core_holdings_by_id = {"core_defensive": core1_hold, "core_equity": core2_hold}

    # Candidate 1: Orthogonal non-gold commodity + cash alpha (should PROMOTE)
    orth_ret = 0.65 * r_cmdty + 0.35 * r_cash + rng.normal(0.00035, 0.0035, size=n)
    c1 = evaluate_admission_v3(
        strategy_id="cand_orthogonal_commodity_cta",
        spliced_daily=pd.DataFrame({"trade_date": dates, "net_return": orth_ret}),
        candidate_holdings=_const_holdings({"159980.SZ": 0.65, "511880.SH": 0.35}),
        core_daily_by_id=core_daily_by_id,
        core_holdings_by_id=core_holdings_by_id,
        bucket_map=bucket_map,
        asset_returns=asset_returns,
        clone_group_map=clone_map,
        strategy_profile="offensive",
        v3_rules=v3_rules,
    )

    # Candidate 2: Disguised CGB+Gold clone (should REJECT on G2/G3/G4)
    clone_ret = 0.75 * r_bond + 0.25 * r_gold
    c2 = evaluate_admission_v3(
        strategy_id="cand_disguised_cgb_gold_clone",
        spliced_daily=pd.DataFrame({"trade_date": dates, "net_return": clone_ret}),
        candidate_holdings=_const_holdings({"511010.SH": 0.75, "518880.SH": 0.25}),
        core_daily_by_id=core_daily_by_id,
        core_holdings_by_id=core_holdings_by_id,
        bucket_map=bucket_map,
        asset_returns=asset_returns,
        clone_group_map=clone_map,
        strategy_profile="defensive",
        v3_rules=v3_rules,
    )

    # Candidate 3: Late-listed 2015 crash bomb (should REJECT on G1 crash_2015)
    etf_only_mask = dates >= pd.Timestamp("2016-11-04")
    c3 = evaluate_admission_v3(
        strategy_id="cand_2015_crash_blindspot",
        spliced_daily=pd.DataFrame({"trade_date": dates, "net_return": r_small_crash}),
        etf_only_daily=pd.DataFrame(
            {"trade_date": dates[etf_only_mask], "net_return": r_small_crash[etf_only_mask]}
        ),
        candidate_holdings=_const_holdings({"512100.SH": 1.0}),
        core_daily_by_id=core_daily_by_id,
        core_holdings_by_id=core_holdings_by_id,
        bucket_map=bucket_map,
        asset_returns=asset_returns,
        clone_group_map=clone_map,
        strategy_profile="offensive",
        v3_rules=v3_rules,
    )

    return [c1, c2, c3]


def _render_markdown(certificates: list[AdmissionV3Certificate], mode: str) -> str:
    lines = [
        "# ETF Strategy Admission v3.0 Gate Diagnostic Report",
        "",
        f"- **Mode**: `{mode}`",
        f"- **Generated (UTC)**: `{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}`",
        f"- **Total Candidates**: `{len(certificates)}`",
        "",
        "## Executive Summary",
        "",
        (
            "| Strategy ID | Verdict | G1 Splice | G2 Lookthrough "
            "| G3 Residual | G4 Counterfactual | Flags |"
        ),
        "| :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for cert in certificates:
        st = cert.summary.get("gate_statuses", {})
        flag_str = ", ".join(cert.flags) if cert.flags else "—"
        lines.append(
            f"| `{cert.strategy_id}` | **{cert.verdict}** | {st.get('G1', 'N/A')} "
            f"| {st.get('G2', 'N/A')} | {st.get('G3', 'N/A')} | {st.get('G4', 'N/A')} "
            f"| {flag_str} |"
        )
    lines.append("")
    lines.append("## Per-Gate Failure Breakdown")
    lines.append("")
    for cert in certificates:
        if cert.verdict == "PROMOTE":
            continue
        lines.append(f"### `{cert.strategy_id}` ({cert.verdict})")
        for gid in ("G1", "G2", "G3", "G4"):
            gres = cert.gate_results.get(gid, {})
            if gres.get("status") != "PASS":
                gflags = ", ".join(gres.get("flags", [])) or "none"
                lines.append(f"- **{gid}** (`{gres.get('status')}`): flags=`{gflags}`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run read-only v3.0 admission gate diagnostics (G1-G4)."
    )
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES_PATH)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    parser.add_argument("--buckets", type=Path, default=DEFAULT_BUCKETS_PATH)
    parser.add_argument("--ledgers-dir", type=Path, default=None)
    parser.add_argument("--etf-only-dir", type=Path, default=None)
    parser.add_argument("--asset-returns", type=Path, default=None)
    parser.add_argument("--proxy-receipt", type=Path, default=None)
    parser.add_argument("--core-ids", type=str, default="")
    parser.add_argument(
        "--profile", type=str, default="defensive", choices=["defensive", "offensive"]
    )
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--output-md", type=Path, default=None)
    parser.add_argument("--self-check", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    rules_path = args.rules / "rules.yaml" if args.rules.is_dir() else args.rules
    if not rules_path.is_file():
        print(f"ERROR: rules file not found: {rules_path}", file=sys.stderr)
        return 2

    v3_rules = load_v3_rules(rules_path)

    if args.self_check:
        certificates = _run_self_check_fixtures(v3_rules)
        mode = "self_check"
    else:
        if args.ledgers_dir is None:
            print("ERROR: --ledgers-dir is required unless --self-check is set.", file=sys.stderr)
            return 2
        bucket_map, clone_map = _load_bucket_and_clone_maps(args.catalog, args.buckets)
        ledgers = _discover_ledgers(args.ledgers_dir)
        etf_only_ledgers = (
            _discover_ledgers(args.etf_only_dir) if args.etf_only_dir is not None else {}
        )
        asset_returns_df = (
            _read_frame(args.asset_returns) if args.asset_returns is not None else None
        )
        proxy_receipt_data: dict[str, object] = {}
        if args.proxy_receipt is not None:
            if not args.proxy_receipt.is_file():
                print(
                    f"ERROR: proxy receipt file not found: {args.proxy_receipt}",
                    file=sys.stderr,
                )
                return 2
            loaded_receipt = json.loads(args.proxy_receipt.read_text(encoding="utf-8"))
            if isinstance(loaded_receipt, dict):
                proxy_receipt_data = loaded_receipt

        core_ids = [s.strip() for s in args.core_ids.split(",") if s.strip()]
        if not core_ids:
            core_ids = list(v3_rules.get("core_engine_ids", []))
        missing_core_ids = [cid for cid in core_ids if cid not in ledgers]
        if missing_core_ids:
            print(
                f"WARNING: configured core_ids missing from ledgers-dir: {missing_core_ids}",
                file=sys.stderr,
            )
        core_daily = {cid: ledgers[cid][0] for cid in core_ids if cid in ledgers}
        core_holdings = {cid: ledgers[cid][1] for cid in core_ids if cid in ledgers}

        certificates = []
        for sid, (daily, holdings) in sorted(ledgers.items()):
            # Leave-one-out self-exclusion so core candidates are not compared to themselves.
            cand_core_daily = {cid: df for cid, df in core_daily.items() if cid != sid}
            cand_core_holdings = {cid: df for cid, df in core_holdings.items() if cid != sid}
            etf_only_daily = etf_only_ledgers[sid][0] if sid in etf_only_ledgers else None
            cert = evaluate_admission_v3(
                strategy_id=sid,
                spliced_daily=daily,
                candidate_holdings=holdings,
                core_daily_by_id=cand_core_daily,
                core_holdings_by_id=cand_core_holdings,
                bucket_map=bucket_map,
                etf_only_daily=etf_only_daily,
                proxy_receipt=proxy_receipt_data,
                asset_returns=asset_returns_df,
                clone_group_map=clone_map or None,
                strategy_profile=args.profile,
                v3_rules=v3_rules,
            )
            certificates.append(cert)
        mode = "ledgers_dir"

    verdict_counts: dict[str, int] = {}
    for cert in certificates:
        verdict_counts[cert.verdict] = verdict_counts.get(cert.verdict, 0) + 1

    payload = {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "rule_set_id": v3_rules["rule_set_id"],
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": {"total": len(certificates), "by_verdict": verdict_counts},
        "certificates": [cert.to_dict() for cert in certificates],
    }

    md_text = _render_markdown(certificates, mode=mode)

    if args.output_json is not None:
        _atomic_write_text(
            args.output_json,
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            + "\n",
        )
    if args.output_md is not None:
        _atomic_write_text(args.output_md, md_text)
    else:
        print(md_text)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
