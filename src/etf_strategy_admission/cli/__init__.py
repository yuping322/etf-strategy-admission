"""Command line interface package for ``etf_strategy_admission``."""

from __future__ import annotations

import argparse
from collections.abc import Callable

from ..artifacts import sha256_json
from ..automated_governance import (
    build_ai_audit,
    build_automated_eligibility,
    build_automated_freeze,
    build_data_technical_policy,
    build_equivalence_audit,
    build_technical_evidence_set,
    load_technical_evidence_set,
    persist_ai_audit,
    persist_automated_eligibility,
    persist_automated_freeze,
    persist_data_technical_policy,
    persist_equivalence_audit,
)
from ..config import load_config, normalize_daily_config_paths
from ..daily_paper import load_daily_config, run_daily_paper
from ..daily_report import render_daily_report
from ..data.analysis_v2_provider import AnalysisV2ETFProvider
from ..data.bundle import verify_bundle_manifest, write_bundle_manifest
from ..data.contracts import ETFDataProvider
from ..data.export import export_bundle
from ..data.governance import build_data_governance_signoff, persist_data_governance_signoff
from ..data.parquet_provider import ParquetETFProvider
from ..data.source_adapters import load_source_config
from ..dependency.equivalence import compare_signal_frames, write_equivalence_report
from ..dependency.lock import (
    load_lock,
    verify_installed_release,
)
from ..dependency.lock import (
    write_analysis_v2_wheel_lock as write_wheel_lock,
)
from ..dependency.registry_lock import verify_registry_lock, write_registry_lock
from ..dependency.source_evidence import verify_source_evidence
from ..dependency.wheel_lock import verify_wheel_lock
from ..dependency.wheel_lock import write_strategy_wheels_lock as write_strategy_wheel_lock
from ..evaluation import build_evaluation_freeze, persist_evaluation_freeze
from ..forward import (
    ForwardStateCorruptionError,
    load_forward_daily_pnl,
    rebuild_forward_state,
)
from ..governance import (
    build_data_governance_policy,
    build_equivalence_approval,
    build_forward_eligibility,
    build_strategy_freeze,
    persist_data_governance_policy,
    persist_data_policy_receipt,
    persist_equivalence_approval,
    persist_forward_eligibility,
    persist_strategy_freeze,
    verify_data_policy,
)
from ..lifecycle import (
    build_activation_plan,
    create_approval,
    persist_activation_plan,
    persist_approval,
)
from ..lockbox import build_lockbox_from_run, persist_lockbox
from ..paper_book import replay_paper_book, settle_t1_session, write_t_session
from ..periodic import (
    review_forward_periodically,
    review_strategy_periodically,
    run_periodic_review,
)
from ..registry import (
    StrategyRegistry,
    discover_installed_strategy_registry,
    discover_strategy_registry,
)
from ..runner import evaluate_config
from ..runner_support import fixture_provider, fixture_registry
from ..trial_artifacts import build_trial_census_artifact
from . import admission_cmd, eval_cmd, gov_cmd, paper_cmd, research_cmd
from .common import (
    bind_calendar_overrides as _bind_calendar_overrides,
)
from .common import (
    read_frame as _read_frame,
)
from .common import (
    resolve_baseline_run as _resolve_baseline_run,
)
from .gov_cmd import _automated_dependency_hashes
from .paper_cmd import (
    DAILY_BLOCKED_STATUSES as _DAILY_BLOCKED_STATUSES,
)
from .paper_cmd import (
    daily_paper_exit_code as _daily_paper_exit_code,
)

CommandHandler = Callable[[argparse.Namespace], int]

_COMMAND_MODULES = (admission_cmd, eval_cmd, gov_cmd, research_cmd, paper_cmd)

HANDLERS: dict[str, CommandHandler] = {
    **admission_cmd.HANDLERS,
    **eval_cmd.HANDLERS,
    **gov_cmd.HANDLERS,
    **research_cmd.HANDLERS,
    **paper_cmd.HANDLERS,
}


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level ``etf-admission`` argument parser."""
    parser = argparse.ArgumentParser(prog="etf-admission")
    sub = parser.add_subparsers(dest="command", required=True)
    for module in _COMMAND_MODULES:
        module.register_parsers(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and dispatch to the registered subcommand handler."""
    args = build_parser().parse_args(argv)
    _bind_calendar_overrides(getattr(args, "project_root", None))
    handler = HANDLERS.get(args.command)
    if handler is None:
        raise SystemExit(f"unknown command: {args.command}")
    return handler(args)


__all__ = [
    "AnalysisV2ETFProvider",
    "ETFDataProvider",
    "ForwardStateCorruptionError",
    "HANDLERS",
    "ParquetETFProvider",
    "StrategyRegistry",
    "_DAILY_BLOCKED_STATUSES",
    "_automated_dependency_hashes",
    "_bind_calendar_overrides",
    "_daily_paper_exit_code",
    "_read_frame",
    "_resolve_baseline_run",
    "build_activation_plan",
    "build_ai_audit",
    "build_automated_eligibility",
    "build_automated_freeze",
    "build_data_governance_policy",
    "build_data_governance_signoff",
    "build_data_technical_policy",
    "build_equivalence_approval",
    "build_equivalence_audit",
    "build_evaluation_freeze",
    "build_forward_eligibility",
    "build_lockbox_from_run",
    "build_parser",
    "build_strategy_freeze",
    "build_technical_evidence_set",
    "build_trial_census_artifact",
    "compare_signal_frames",
    "create_approval",
    "discover_installed_strategy_registry",
    "discover_strategy_registry",
    "evaluate_config",
    "export_bundle",
    "fixture_provider",
    "fixture_registry",
    "load_config",
    "load_daily_config",
    "load_forward_daily_pnl",
    "load_lock",
    "load_source_config",
    "load_technical_evidence_set",
    "main",
    "normalize_daily_config_paths",
    "persist_activation_plan",
    "persist_ai_audit",
    "persist_approval",
    "persist_automated_eligibility",
    "persist_automated_freeze",
    "persist_data_governance_policy",
    "persist_data_governance_signoff",
    "persist_data_policy_receipt",
    "persist_data_technical_policy",
    "persist_equivalence_approval",
    "persist_equivalence_audit",
    "persist_evaluation_freeze",
    "persist_forward_eligibility",
    "persist_lockbox",
    "persist_strategy_freeze",
    "rebuild_forward_state",
    "render_daily_report",
    "replay_paper_book",
    "review_forward_periodically",
    "review_strategy_periodically",
    "run_daily_paper",
    "run_periodic_review",
    "settle_t1_session",
    "sha256_json",
    "verify_bundle_manifest",
    "verify_data_policy",
    "verify_installed_release",
    "verify_registry_lock",
    "verify_source_evidence",
    "verify_wheel_lock",
    "write_bundle_manifest",
    "write_equivalence_report",
    "write_registry_lock",
    "write_strategy_wheel_lock",
    "write_t_session",
    "write_wheel_lock",
]
