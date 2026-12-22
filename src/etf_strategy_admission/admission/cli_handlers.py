"""CLI subparser registration and handlers for the in-repo ETF admission loop."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pandas as pd

from ..data.parquet_provider import ParquetETFProvider
from ..registry import RegisteredStrategy, discover_strategy_registry
from ..runner_support import fixture_provider
from .passport_verify import verify_etf_passport
from .pipeline import run_admission_check


def register_admission_subparsers(sub: Any) -> None:
    """Register ``admit-check`` and ``passport-verify`` subcommands on the main CLI parser."""
    admit = sub.add_parser(
        "admit-check",
        help="Run Gate 1-5 ETF admission, append TrialLedger, and issue dual-SHA256 passport",
    )
    admit.add_argument("--strategy", required=True, help="strategy_id (e.g. etf_anchor_wide_grid)")
    admit.add_argument("--version", default="v1", help="strategy version (default: v1)")
    admit.add_argument(
        "--profile", required=True, help="profile_id under strategies/<id>/profiles/"
    )
    admit.add_argument("--project-root", type=Path, default=Path.cwd())
    admit.add_argument("--parquet-root", type=Path, default=None)
    admit.add_argument("--prices-parquet", type=Path, default=None)
    admit.add_argument("--instruments-parquet", type=Path, default=None)
    admit.add_argument("--passports-dir", type=Path, default=None)
    admit.add_argument("--ledger", type=Path, default=None)
    admit.add_argument("--upstream-trials", type=int, default=0)
    admit.add_argument("--start-date", default=None)
    admit.add_argument("--end-date", default=None)
    admit.add_argument(
        "--benchmark-mode",
        default="same_avg_weight_bh",
        choices=["same_avg_weight_bh", "equal_weight_universe", "absolute"],
    )
    admit.add_argument(
        "--ortho-scope",
        default="standalone_new_track",
        choices=["incremental", "standalone_new_track"],
    )
    admit.add_argument("--reference-returns-csv", type=Path, default=None)
    admit.add_argument("--validity-days", type=int, default=180)
    admit.add_argument("--pass-dsr", type=float, default=0.95)
    admit.add_argument("--watch-dsr", type=float, default=0.80)
    admit.add_argument("--max-pbo", type=float, default=0.50)
    admit.add_argument("--max-placebo-p", type=float, default=0.05)
    admit.add_argument("--min-nw-tstat", type=float, default=1.65)
    admit.add_argument("--corr-hard-cap", type=float, default=0.75)

    pver = sub.add_parser(
        "passport-verify",
        help="Verify a dual-SHA256 ETF strategy admission passport (logic_sha256 + weights_sha256)",
    )
    pver.add_argument("--passport", type=Path, required=True)
    pver.add_argument("--project-root", type=Path, default=Path.cwd())
    pver.add_argument("--verify-weights", action="store_true", default=True)
    pver.add_argument("--no-verify-weights", dest="verify_weights", action="store_false")
    pver.add_argument("--no-verify-logic", dest="verify_logic", action="store_false", default=True)
    pver.add_argument("--parquet-root", type=Path, default=None)


def handle_admission_command(args: argparse.Namespace) -> int | None:
    """Dispatch ``admit-check`` or ``passport-verify``; return None for unrelated commands."""
    if args.command == "admit-check":
        project_root = args.project_root.resolve()
        start_s = args.start_date or "2010-01-01"
        end_s = args.end_date or "2099-12-31"
        data_snapshot_sha = ""
        if args.prices_parquet is not None and args.instruments_parquet is not None:
            prices = pd.read_parquet(args.prices_parquet)
            instruments = pd.read_parquet(args.instruments_parquet)
        elif args.parquet_root is not None:
            provider = ParquetETFProvider(args.parquet_root)
            instruments = provider.instrument_master()
            prices = provider.prices(start_s, end_s)
            snap = provider.snapshot()
            data_snapshot_sha = str(snap.get("snapshot_sha256", snap.get("data_snapshot_id", "")))
        else:
            prov = fixture_provider()
            instruments = prov.instrument_master()
            prices = prov.prices(start_s, end_s)
            snap = prov.snapshot()
            data_snapshot_sha = str(snap.get("snapshot_sha256", snap.get("data_snapshot_id", "")))

        registry = discover_strategy_registry(project_root, instruments)
        registered = registry.resolve(args.strategy, args.version)

        ref_returns: pd.DataFrame | None = None
        if args.reference_returns_csv is not None:
            ref_returns = pd.read_csv(args.reference_returns_csv, index_col=0, parse_dates=True)

        outcome = run_admission_check(
            registered=registered,
            profile_id=args.profile,
            prices=prices,
            instruments=instruments,
            project_root=project_root,
            passports_dir=args.passports_dir,
            ledger_path=args.ledger,
            upstream_trials=args.upstream_trials,
            start_date=args.start_date,
            end_date=args.end_date,
            benchmark_mode=args.benchmark_mode,
            ortho_scope=args.ortho_scope,
            reference_returns=ref_returns,
            data_snapshot_sha256=data_snapshot_sha,
            validity_days=args.validity_days,
            pass_dsr=args.pass_dsr,
            watch_dsr=args.watch_dsr,
            max_pbo=args.max_pbo,
            max_placebo_p=args.max_placebo_p,
            min_nw_tstat=args.min_nw_tstat,
            corr_hard_cap=args.corr_hard_cap,
        )
        print(
            json.dumps(
                {
                    "verdict": outcome.passport.verdict,
                    "passport_path": str(outcome.passport_path),
                    "weights_path": str(outcome.weights_path),
                    "logic_sha256": outcome.passport.logic_sha256,
                    "weights_sha256": outcome.passport.weights_sha256,
                    "trial_count_used": outcome.passport.trial_count_used,
                    "reasons": list(outcome.passport.reasons),
                    "soft_warnings": list(outcome.passport.soft_warnings),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0 if outcome.passport.verdict == "PASS" else 1

    if args.command == "passport-verify":
        project_root = args.project_root.resolve()
        registered_obj: RegisteredStrategy | None = None
        if args.verify_logic:
            if args.parquet_root is not None:
                instruments = ParquetETFProvider(args.parquet_root).instrument_master()
            else:
                instruments = fixture_provider().instrument_master()
            registry = discover_strategy_registry(project_root, instruments)
            try:
                raw_p = json.loads(args.passport.read_text(encoding="utf-8"))
                sid = str(raw_p.get("strategy_id", ""))
                ver = str(raw_p.get("strategy_version", "v1"))
                if sid:
                    registered_obj = registry.resolve(sid, ver)
            except Exception:
                registered_obj = None
        res = verify_etf_passport(
            args.passport,
            project_root=project_root,
            registered=registered_obj,
            verify_logic=args.verify_logic,
            verify_weights=args.verify_weights,
        )
        print(
            json.dumps(
                {
                    "valid": res.valid,
                    "schema_version": res.schema_version,
                    "verdict": res.verdict,
                    "strategy_id": res.strategy_id,
                    "profile_id": res.profile_id,
                    "errors": list(res.errors),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0 if res.valid else 1

    return None
