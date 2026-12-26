"""L2 research, portfolio backtest, and equivalence review CLI subcommands."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .common import cli_attr, emit_json, emit_text, logger


def register_parsers(sub: Any) -> None:
    equivalence = sub.add_parser("equivalence-verify")
    equivalence.add_argument("--expected", type=Path, required=True)
    equivalence.add_argument("--actual", type=Path, required=True)
    equivalence.add_argument("--output", type=Path, required=True)
    equivalence.add_argument("--strategy-id", required=True)
    equivalence.add_argument("--strategy-version", default="v1")
    equivalence.add_argument("--source-evidence-id", required=True)
    equivalence.add_argument("--min-precision", type=float, default=0.99)
    equivalence.add_argument("--min-recall", type=float, default=0.99)
    equivalence.add_argument("--max-weight-mae", type=float, default=1e-8)

    equivalence_approve = sub.add_parser(
        "equivalence-approve", help="legacy human approval compatibility; not personal mode"
    )
    equivalence_approve.add_argument("--candidate-report", type=Path, required=True)
    equivalence_approve.add_argument("--output-root", type=Path, required=True)
    equivalence_approve.add_argument("--strategy-id", required=True)
    equivalence_approve.add_argument("--strategy-version", required=True)
    equivalence_approve.add_argument("--source-evidence-id", required=True)
    equivalence_approve.add_argument("--reviewer", required=True)
    equivalence_approve.add_argument("--reviewed-at", required=True)
    equivalence_approve.add_argument("--notes", default="")
    for name in ("timing", "source-independence", "universe", "ranking", "weighting"):
        equivalence_approve.add_argument(f"--{name}-checked", action="store_true")
    equivalence_approve.add_argument("--decision", choices=("verified", "rejected"), required=True)

    portfolio_bt = sub.add_parser("portfolio-backtest")
    portfolio_bt.add_argument("--portfolio-policy", type=Path, required=True)
    portfolio_bt.add_argument("--parquet-root", type=Path, required=True)
    portfolio_bt.add_argument("--output-root", type=Path, required=True)
    portfolio_bt.add_argument("--run-id", required=True)
    portfolio_bt.add_argument("--start-date", default=None)
    portfolio_bt.add_argument("--end-date", default=None)
    portfolio_bt.add_argument("--initial-capital", type=float, default=1_000_000.0)
    portfolio_bt.add_argument("--project-root", type=Path, default=Path("."))
    portfolio_bt.add_argument("--strategy-root", type=Path, default=None)
    portfolio_bt.add_argument("--universe-config", type=Path, default=None)
    portfolio_bt.add_argument("--installed-registry", action="store_true")
    portfolio_bt.add_argument("--require-bundle-manifest", action="store_true")


def handle_equivalence_verify(args: argparse.Namespace) -> int:
    report = cli_attr("compare_signal_frames")(
        cli_attr("_read_frame")(args.expected),
        cli_attr("_read_frame")(args.actual),
        strategy_id=args.strategy_id,
        strategy_version=args.strategy_version,
        source_evidence_id=args.source_evidence_id,
        min_precision=args.min_precision,
        min_recall=args.min_recall,
        max_weight_mae=args.max_weight_mae,
    )
    cli_attr("write_equivalence_report")(report, args.output)
    emit_json(report, indent=2, sort_keys=True, ensure_ascii=False)
    return 0 if report["status"] == "PASS" else 1


def handle_equivalence_approve(args: argparse.Namespace) -> int:
    approval = cli_attr("build_equivalence_approval")(
        args.candidate_report,
        strategy_id=args.strategy_id,
        strategy_version=args.strategy_version,
        source_evidence_id=args.source_evidence_id,
        timing_checked=args.timing_checked,
        source_independence_checked=args.source_independence_checked,
        universe_checked=args.universe_checked,
        ranking_checked=args.ranking_checked,
        weighting_checked=args.weighting_checked,
        decision=args.decision,
        reviewer=args.reviewer,
        reviewed_at=args.reviewed_at,
        notes=args.notes,
    )
    emit_text(cli_attr("persist_equivalence_approval")(approval, args.output_root))
    return 0


def handle_portfolio_backtest(args: argparse.Namespace) -> int:
    from ..portfolio.backtest import run_portfolio_backtest

    bt_provider = cli_attr("ParquetETFProvider")(
        args.parquet_root,
        require_manifest=bool(args.require_bundle_manifest),
    )
    if args.installed_registry and args.strategy_root is not None:
        raise SystemExit("--installed-registry and --strategy-root are mutually exclusive")
    if args.installed_registry:
        bt_registry = cli_attr("discover_installed_strategy_registry")(
            bt_provider.instrument_master()
        )
    elif args.strategy_root is not None:
        bt_registry = cli_attr("discover_strategy_registry")(
            args.project_root,
            bt_provider.instrument_master(),
            strategy_root=args.strategy_root,
        )
    else:
        bt_registry = cli_attr("discover_strategy_registry")(
            args.project_root,
            bt_provider.instrument_master(),
        )
    uni_path = (
        args.universe_config.resolve()
        if args.universe_config is not None
        else args.project_root.resolve() / "config" / "universe_memberships.yaml"
    )
    receipt = run_portfolio_backtest(
        policy_path=args.portfolio_policy,
        provider=bt_provider,
        registry=bt_registry,
        output_root=args.output_root,
        run_id=args.run_id,
        start_date=args.start_date,
        end_date=args.end_date,
        initial_capital=float(args.initial_capital),
        universe_memberships_path=uni_path if uni_path.is_file() else None,
    )
    logger.debug("Completed portfolio backtest run_id=%s", args.run_id)
    emit_json(receipt, indent=2, sort_keys=True, default=str)
    return 0


HANDLERS = {
    "equivalence-verify": handle_equivalence_verify,
    "equivalence-approve": handle_equivalence_approve,
    "portfolio-backtest": handle_portfolio_backtest,
}
