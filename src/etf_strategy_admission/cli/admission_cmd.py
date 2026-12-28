"""CLI subcommands for the in-repo ETF admission loop (``admit-check``, ``passport-verify``)."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import pandas as pd

from ..admission.passport_verify import verify_etf_passport
from ..admission.pipeline import run_admission_check
from ..core.hashing import sha256_file
from ..core.io import load_strict_json, read_table
from ..data.parquet_provider import ParquetETFProvider
from ..data.requirements import load_data_requirements
from ..registry import (
    RegisteredStrategy,
    discover_installed_strategy_registry,
    discover_strategy_registry,
)
from ..runner_support import fixture_provider
from .common import emit_json

logger = logging.getLogger(__name__)


def _compute_snapshot_sha256(snap: dict[str, Any]) -> str:
    direct = snap.get("snapshot_sha256") or snap.get("data_snapshot_id")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    inst_sha = str(snap.get("instrument_sha256", ""))
    price_sha = str(snap.get("price_sha256", ""))
    if inst_sha or price_sha:
        return hashlib.sha256(f"{inst_sha}:{price_sha}".encode()).hexdigest()
    return ""


def _load_extra_datasets(
    provider: ParquetETFProvider,
    registered: RegisteredStrategy,
    start_s: str,
    end_s: str,
) -> dict[str, pd.DataFrame]:
    extra: dict[str, pd.DataFrame] = {}
    req_path = registered.data_requirements_path
    if req_path is None or not req_path.is_file():
        return extra
    try:
        req = load_data_requirements(
            req_path,
            strategy_id=registered.strategy_id,
            strategy_version=registered.version,
        )
    except Exception as exc:
        logger.warning(
            "Failed to load data requirements for %s@%s (%s): %s",
            registered.strategy_id,
            registered.version,
            req_path,
            exc,
        )
        return extra
    core = {"etf_market_daily", "etf_instrument_master"}
    for ds_name in sorted(req.dataset_fields):
        if ds_name in core:
            continue
        try:
            frame = provider.dataset(ds_name, start_s, end_s)
        except Exception as exc:
            logger.warning(
                "Skipping unavailable auxiliary dataset %s for %s: %s",
                ds_name,
                registered.strategy_id,
                exc,
            )
            continue
        if frame is not None and not frame.empty:
            extra[ds_name] = frame
    return extra


def register_parsers(sub: Any) -> None:
    """Register ``admit-check`` and ``passport-verify`` subcommands."""
    admit = sub.add_parser(
        "admit-check",
        help="Run Gate 1-4 ETF admission, append TrialLedger, and issue dual-SHA256 passport",
    )
    admit.add_argument("--strategy", required=True, help="strategy_id (e.g. etf_anchor_wide_grid)")
    admit.add_argument("--version", default="v1", help="strategy version (default: v1)")
    admit.add_argument(
        "--profile", required=True, help="profile_id under strategies/<id>/profiles/"
    )
    admit.add_argument("--project-root", type=Path, default=Path.cwd())
    admit.add_argument("--strategy-root", type=Path, default=None)
    admit.add_argument("--installed-registry", action="store_true")
    admit.add_argument("--parquet-root", type=Path, default=None)
    admit.add_argument("--prices-parquet", type=Path, default=None)
    admit.add_argument("--instruments-parquet", type=Path, default=None)
    admit.add_argument(
        "--fixture", action="store_true", help="Explicitly use synthetic fixture data"
    )
    admit.add_argument(
        "--allow-fixture-pass",
        action="store_true",
        help="Allow issuing PASS verdict on synthetic fixture data (testing only)",
    )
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
    admit.add_argument(
        "--redteam",
        action="store_true",
        help="Run 5-step red-team overfitting & viability audit and embed into passport",
    )
    admit.add_argument(
        "--redteam-policy",
        type=Path,
        default=None,
        help="Optional custom redteam_policy.yaml path (implies --redteam)",
    )

    pver = sub.add_parser(
        "passport-verify",
        help="Verify a dual-SHA256 ETF strategy admission passport (logic_sha256 + weights_sha256)",
    )
    pver.add_argument("--passport", type=Path, required=True)
    pver.add_argument("--project-root", type=Path, default=Path.cwd())
    pver.add_argument("--strategy-root", type=Path, default=None)
    pver.add_argument("--installed-registry", action="store_true")
    pver.add_argument("--verify-weights", action="store_true", default=True)
    pver.add_argument("--no-verify-weights", dest="verify_weights", action="store_false")
    pver.add_argument("--no-verify-logic", dest="verify_logic", action="store_false", default=True)
    pver.add_argument("--parquet-root", type=Path, default=None)


def handle_admit_check(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    start_s = args.start_date or "2010-01-01"
    end_s = args.end_date or "2099-12-31"
    has_prices = args.prices_parquet is not None
    has_inst = args.instruments_parquet is not None
    if has_prices != has_inst:
        emit_json(
            {
                "verdict": "REJECT",
                "error": "both --prices-parquet and --instruments-parquet are required",
            },
            indent=2,
            sort_keys=False,
        )
        return 2

    selected_sources = sum(
        [
            bool(has_prices or has_inst),
            args.parquet_root is not None,
            bool(args.fixture),
        ]
    )
    if selected_sources > 1:
        raise SystemExit(
            "--parquet-root, --prices-parquet/--instruments-parquet, and --fixture "
            "are mutually exclusive"
        )
    parquet_prov: ParquetETFProvider | None = None
    data_snapshot_sha = ""
    if has_prices and has_inst:
        prices = pd.read_parquet(args.prices_parquet)
        instruments = pd.read_parquet(args.instruments_parquet)
        data_snapshot_sha = hashlib.sha256(
            f"{sha256_file(args.instruments_parquet)}:{sha256_file(args.prices_parquet)}".encode()
        ).hexdigest()
    elif args.parquet_root is not None:
        parquet_prov = ParquetETFProvider(args.parquet_root)
        instruments = parquet_prov.instrument_master()
        prices = parquet_prov.prices(start_s, end_s)
        data_snapshot_sha = _compute_snapshot_sha256(parquet_prov.snapshot())
    elif args.fixture:
        prov = fixture_provider()
        instruments = prov.instrument_master()
        prices = prov.prices(start_s, end_s)
        data_snapshot_sha = _compute_snapshot_sha256(prov.snapshot())
    else:
        emit_json(
            {
                "verdict": "REJECT",
                "error": (
                    "explicit data source required: pass --parquet-root, "
                    "both --prices-parquet and --instruments-parquet, or --fixture"
                ),
            },
            indent=2,
            sort_keys=False,
        )
        return 2

    if args.installed_registry and args.strategy_root is not None:
        raise SystemExit("--installed-registry and --strategy-root are mutually exclusive")
    if args.installed_registry:
        registry = discover_installed_strategy_registry(instruments)
    else:
        registry = discover_strategy_registry(
            project_root, instruments, strategy_root=args.strategy_root
        )
    registered = registry.resolve(args.strategy, args.version)

    extra_datasets: dict[str, pd.DataFrame] = {}
    if parquet_prov is not None:
        extra_datasets = _load_extra_datasets(parquet_prov, registered, start_s, end_s)

    ref_returns: pd.DataFrame | None = None
    if args.reference_returns_csv is not None:
        ref_returns = read_table(args.reference_returns_csv, index_col=0, parse_dates=True)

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
        extra_datasets=extra_datasets or None,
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
        require_redteam=bool(args.redteam),
        redteam_policy_path=args.redteam_policy,
        forbid_pass_reason=(
            "FIXTURE_DATA_FORBIDDEN_FOR_PASS"
            if (args.fixture and not args.allow_fixture_pass)
            else None
        ),
    )

    verdict = outcome.passport.verdict
    reasons = list(outcome.passport.reasons)

    emit_json(
        {
            "verdict": verdict,
            "passport_path": str(outcome.passport_path),
            "weights_path": str(outcome.weights_path),
            "data_snapshot_sha256": outcome.passport.data_snapshot_sha256,
            "logic_sha256": outcome.passport.logic_sha256,
            "weights_sha256": outcome.passport.weights_sha256,
            "trial_count_used": outcome.passport.trial_count_used,
            "reasons": reasons,
            "soft_warnings": list(outcome.passport.soft_warnings),
        },
        indent=2,
        sort_keys=False,
    )
    return 0 if verdict == "PASS" else 1


def handle_passport_verify(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    registered_obj: RegisteredStrategy | None = None
    resolve_error: str | None = None
    if args.verify_logic:
        if args.parquet_root is not None:
            instruments = ParquetETFProvider(args.parquet_root).instrument_master()
        else:
            instruments = fixture_provider().instrument_master()
        if args.installed_registry and args.strategy_root is not None:
            raise SystemExit("--installed-registry and --strategy-root are mutually exclusive")
        if args.installed_registry:
            registry = discover_installed_strategy_registry(instruments)
        else:
            registry = discover_strategy_registry(
                project_root, instruments, strategy_root=args.strategy_root
            )
        try:
            raw_p = load_strict_json(args.passport)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            resolve_error = f"PASSPORT_READ_ERROR: {exc}"
        else:
            if not isinstance(raw_p, dict):
                resolve_error = "PASSPORT_NOT_OBJECT"
            else:
                sid = raw_p.get("strategy_id")
                ver = raw_p.get("strategy_version")
                sid_s = sid.strip() if isinstance(sid, str) else ""
                ver_s = ver.strip() if isinstance(ver, str) and ver.strip() else "v1"
                if not sid_s:
                    resolve_error = "STRATEGY_ID_MISSING"
                else:
                    try:
                        registered_obj = registry.resolve(sid_s, ver_s)
                    except (KeyError, ValueError, FileNotFoundError) as exc:
                        resolve_error = f"REGISTERED_STRATEGY_RESOLVE_FAILED: {exc}"

    if resolve_error is not None:
        emit_json(
            {
                "valid": False,
                "schema_version": "",
                "verdict": "",
                "strategy_id": "",
                "profile_id": "",
                "errors": [resolve_error],
            },
            indent=2,
            sort_keys=False,
        )
        return 1

    res = verify_etf_passport(
        args.passport,
        project_root=project_root,
        registered=registered_obj,
        verify_logic=args.verify_logic,
        verify_weights=args.verify_weights,
    )
    emit_json(
        {
            "valid": res.valid,
            "schema_version": res.schema_version,
            "verdict": res.verdict,
            "strategy_id": res.strategy_id,
            "profile_id": res.profile_id,
            "errors": list(res.errors),
        },
        indent=2,
        sort_keys=False,
    )
    return 0 if res.valid else 1


HANDLERS = {
    "admit-check": handle_admit_check,
    "passport-verify": handle_passport_verify,
}
