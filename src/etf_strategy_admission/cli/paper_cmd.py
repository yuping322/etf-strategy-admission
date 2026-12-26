"""L3 daily paper trading and forward book CLI subcommands."""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..core.io import load_strict_json
from ..data.contracts import ETFDataProvider
from ..forward import ForwardStateCorruptionError
from ..registry import StrategyRegistry
from .common import cli_attr, emit_json, emit_text, logger

DAILY_BLOCKED_STATUSES = frozenset(
    {
        "FAILED",
        "DATA_BLOCKED",
        "BLOCKED_DATA",
        "BLOCKED_ACCOUNTING",
        "BLOCKED_SIGNAL",
        "BLOCKED_SUBSTRATEGY",
        "REJECTED",
        "REJECTED_RISK_LIMIT",
        "BLOCK",
    }
)


def daily_paper_exit_code(daily_manifest: dict[str, Any]) -> int:
    """Compute the process exit code from a daily paper job manifest."""
    status = str(daily_manifest.get("status", "")).upper()
    if status not in {"PASS", "NO_NEW_SESSION"}:
        return 1
    strategies = daily_manifest.get("strategies")
    if isinstance(strategies, list) and strategies:
        strat_statuses = [str(row.get("status", "")).upper() for row in strategies]
        if all(st in DAILY_BLOCKED_STATUSES for st in strat_statuses):
            return 1
    portfolio = daily_manifest.get("portfolio")
    if isinstance(portfolio, dict) and portfolio:
        p_status = str(portfolio.get("status", "")).upper()
        if p_status in DAILY_BLOCKED_STATUSES:
            return 1
    return 0


def register_parsers(sub: Any) -> None:
    paper = sub.add_parser("paper-session")
    paper.add_argument("--book-root", type=Path, required=True)
    paper.add_argument("--trade-date", required=True)
    paper.add_argument("--strategy-id", required=True)
    paper.add_argument("--version", required=True)
    paper.add_argument("--intent", type=Path, required=True)
    paper.add_argument("--planned-orders", type=Path, required=True)
    paper.add_argument("--config-sha256", required=True)

    settle = sub.add_parser("paper-settle")
    settle.add_argument("--book-root", type=Path, required=True)
    settle.add_argument("--trade-date", required=True)
    settle.add_argument("--strategy-id", required=True)
    settle.add_argument("--execution", type=Path, required=True)
    settle.add_argument("--holdings", type=Path, required=True)
    settle.add_argument("--daily-pnl", type=Path, required=True)
    settle.add_argument("--execution-sha256", default=None)

    replay = sub.add_parser("paper-replay")
    replay.add_argument("--book-root", type=Path, required=True)

    daily = sub.add_parser("daily-paper-run")
    daily.add_argument("--config", type=Path, required=True)
    daily.add_argument("--target-date", default="auto")
    daily.add_argument("--state-dir", type=Path, default=None)
    daily.add_argument("--report-dir", type=Path, default=None)
    daily.add_argument("--project-root", type=Path, default=Path.cwd())
    daily.add_argument("--parquet-root", type=Path, default=None)
    daily.add_argument("--fixture", action="store_true")
    daily.add_argument("--installed-registry", action="store_true")
    daily.add_argument("--evidence-set", default="")
    daily.add_argument("--technical-evidence-set", type=Path, default=None)
    daily.add_argument("--portfolio-policy", type=Path, default=None)
    daily.add_argument("--forward-eligibility", type=Path, default=None)
    daily.add_argument("--data-policy", type=Path, default=None)
    daily.add_argument("--release-manifest", type=Path, default=None)
    daily.add_argument(
        "--strategy",
        action="append",
        default=None,
        help="limit execution to specific enabled strategy_id(s)",
    )

    forward_replay = sub.add_parser("forward-book-replay")
    forward_replay.add_argument("--book-root", type=Path, required=True)
    forward_replay.add_argument("--strategy-id", required=True)
    forward_replay.add_argument("--capital-base", type=float, default=1_000_000.0)

    forward_periodic = sub.add_parser("forward-periodic-review")
    pnl_source = forward_periodic.add_mutually_exclusive_group(required=True)
    pnl_source.add_argument("--pnl", type=Path)
    pnl_source.add_argument("--book-root", type=Path)
    forward_periodic.add_argument("--strategy-id", required=True)
    forward_periodic.add_argument("--version", required=True)
    forward_periodic.add_argument("--output-root", type=Path, required=True)
    forward_periodic.add_argument("--run-id", required=True)
    forward_periodic.add_argument("--min-sessions", type=int, default=20)
    forward_periodic.add_argument(
        "--job-root",
        type=Path,
        default=None,
        help="optional daily-paper job root; terminal data failures are included in review",
    )
    forward_periodic.add_argument("--technical-evidence-set", type=Path, default=None)
    forward_periodic.add_argument(
        "--book-type",
        choices=["strategy", "portfolio"],
        default="strategy",
    )

    daily_report_cmd = sub.add_parser("daily-paper-report")
    daily_report_cmd.add_argument("--job-manifest", type=Path, required=True)
    daily_report_cmd.add_argument("--report-dir", type=Path, required=True)


def handle_paper_session(args: argparse.Namespace) -> int:
    read_frame = cli_attr("_read_frame")
    session = cli_attr("write_t_session")(
        args.book_root,
        trade_date=args.trade_date,
        strategy_id=args.strategy_id,
        strategy_version=args.version,
        intent=read_frame(args.intent),
        planned_orders=read_frame(args.planned_orders),
        config_sha256=args.config_sha256,
    )
    emit_text(session)
    return 0


def handle_paper_settle(args: argparse.Namespace) -> int:
    read_frame = cli_attr("_read_frame")
    session = cli_attr("settle_t1_session")(
        args.book_root,
        trade_date=args.trade_date,
        strategy_id=args.strategy_id,
        execution=read_frame(args.execution),
        holdings=read_frame(args.holdings),
        daily_pnl=read_frame(args.daily_pnl),
        execution_sha256=args.execution_sha256,
    )
    emit_text(session)
    return 0


def handle_paper_replay(args: argparse.Namespace) -> int:
    replay_receipt = cli_attr("replay_paper_book")(args.book_root)
    emit_json(replay_receipt, indent=2, sort_keys=True)
    return 0 if replay_receipt.get("status") == "PASS" else 1


def handle_daily_paper_report(args: argparse.Namespace) -> int:
    emit_text(cli_attr("render_daily_report")(args.job_manifest, args.report_dir))
    return 0


def handle_daily_paper_run(args: argparse.Namespace) -> int:
    daily_config = cli_attr("normalize_daily_config_paths")(
        cli_attr("load_daily_config")(args.config), args.config
    )
    if args.evidence_set:
        daily_config = replace(daily_config, evidence_set_id=args.evidence_set)
    project_root = args.project_root.resolve()
    daily_provider: ETFDataProvider
    daily_registry: StrategyRegistry
    configured_bundle_root = daily_config.data_bundle_root
    if args.fixture and args.parquet_root is not None:
        raise SystemExit("--fixture and --parquet-root are mutually exclusive")
    if args.fixture and args.installed_registry:
        raise SystemExit("--fixture and --installed-registry are mutually exclusive")
    if args.fixture:
        daily_provider = cli_attr("fixture_provider")()
        daily_registry = cli_attr("fixture_registry")(project_root)
    elif args.parquet_root is not None or configured_bundle_root is not None:
        bundle_root = args.parquet_root or configured_bundle_root
        if bundle_root is None:
            raise SystemExit("daily-paper-run data bundle resolution failed")
        daily_provider = cli_attr("ParquetETFProvider")(bundle_root, require_manifest=True)
        if args.installed_registry:
            daily_registry = cli_attr("discover_installed_strategy_registry")(
                daily_provider.instrument_master()
            )
        else:
            daily_registry = cli_attr("discover_strategy_registry")(
                project_root, daily_provider.instrument_master()
            )
    else:
        raise SystemExit("daily-paper-run requires --fixture or --parquet-root")
    daily_manifest = cli_attr("run_daily_paper")(
        daily_config,
        provider=daily_provider,
        registry=daily_registry,
        target_date=args.target_date,
        state_dir=args.state_dir,
        report_dir=args.report_dir,
        forward_eligibility=args.forward_eligibility,
        data_policy=args.data_policy,
        release_manifest=args.release_manifest,
        data_bundle_root=args.parquet_root or configured_bundle_root,
        technical_evidence_set=args.technical_evidence_set,
        strategy_filter=tuple(args.strategy) if args.strategy else None,
        portfolio_policy=args.portfolio_policy,
    )
    job_manifest = (
        (args.state_dir or daily_config.state_dir)
        / "jobs"
        / f"job_id={daily_manifest['job_id']}"
        / "manifest.json"
        if daily_manifest.get("job_id")
        else None
    )
    if job_manifest is not None and job_manifest.exists():
        cli_attr("render_daily_report")(job_manifest, args.report_dir or daily_config.report_dir)
    logger.debug("Completed daily-paper-run status=%s", daily_manifest.get("status"))
    emit_json(daily_manifest, indent=2, sort_keys=True, ensure_ascii=False, default=str)
    return daily_paper_exit_code(daily_manifest)


def handle_forward_book_replay(args: argparse.Namespace) -> int:
    strategy_id = str(args.strategy_id)
    if (
        not strategy_id
        or "/" in strategy_id
        or "\\" in strategy_id
        or ".." in strategy_id
        or strategy_id in {".", ".."}
    ):
        emit_json(
            {
                "status": "BLOCK",
                "reason": "invalid_strategy_id",
                "strategy_id": strategy_id,
            },
            indent=2,
            sort_keys=True,
        )
        return 1
    book_root = args.book_root
    strategy_root = book_root / f"strategy_id={strategy_id}"
    if (
        not book_root.is_dir()
        or not strategy_root.is_dir()
        or not any(strategy_root.glob("trade_date=*/plan_manifest.json"))
    ):
        emit_json(
            {
                "status": "BLOCK",
                "reason": "empty_forward_book",
                "book_root": str(book_root),
                "strategy_id": strategy_id,
            },
            indent=2,
            sort_keys=True,
        )
        return 1
    try:
        state = cli_attr("rebuild_forward_state")(book_root, strategy_id, args.capital_base)
    except ForwardStateCorruptionError as exc:
        logger.warning("Forward state corruption for strategy_id=%s: %s", strategy_id, exc)
        emit_json(
            {
                "status": "BLOCK",
                "reason": "forward_state_corruption",
                "error": str(exc),
                "strategy_id": strategy_id,
            },
            indent=2,
            sort_keys=True,
        )
        return 1
    emit_json({"status": "PASS", **state.__dict__}, indent=2, sort_keys=True, default=str)
    return 0


def handle_forward_periodic_review(args: argparse.Namespace) -> int:
    frame = (
        cli_attr("_read_frame")(args.pnl)
        if args.pnl is not None
        else cli_attr("load_forward_daily_pnl")(
            args.book_root, args.strategy_id, job_root=args.job_root
        )
    )
    evidence_set_id = ""
    if args.technical_evidence_set is not None:
        evidence, evidence_paths = cli_attr("load_technical_evidence_set")(
            args.technical_evidence_set
        )
        eligibility = load_strict_json(evidence_paths["eligibility"])
        id_mismatch = args.book_type == "strategy" and (
            evidence.get("strategy_id") != args.strategy_id
            or evidence.get("strategy_version") != args.version
        )
        if (
            id_mismatch
            or eligibility.get("allowed") is not True
            or eligibility.get("evidence_class") != "automated"
        ):
            raise SystemExit("technical evidence set is not eligible for this personal review")
        evidence_set_id = str(evidence.get("evidence_set_id", ""))
    run_path = cli_attr("run_periodic_review")(
        frame,
        output_root=args.output_root,
        run_id=args.run_id,
        strategy_id=args.strategy_id,
        strategy_version=args.version,
        previous_status="paper",
        min_sessions=args.min_sessions,
        forward=True,
        evidence_set_id=evidence_set_id,
    )
    result = cli_attr("review_forward_periodically")(
        frame,
        strategy_id=args.strategy_id,
        strategy_version=args.version,
        previous_status="paper",
    )
    emit_json(
        {"run_path": str(run_path), "board": result.board.to_dict("records")},
        indent=None,
        sort_keys=False,
        default=str,
    )
    return 0 if result.recommendation not in {"Kill", "Degrade"} else 1


HANDLERS = {
    "paper-session": handle_paper_session,
    "paper-settle": handle_paper_settle,
    "paper-replay": handle_paper_replay,
    "daily-paper-run": handle_daily_paper_run,
    "daily-paper-report": handle_daily_paper_report,
    "forward-book-replay": handle_forward_book_replay,
    "forward-periodic-review": handle_forward_periodic_review,
}
