"""L1 admission subpackage (engine, periodic review, and in-repo admission loop)."""

from .causality import Gate1Result, replay_strategy_weights, run_gate1
from .engine import (
    BUNDLE_KNOWN_AT_TIMING_VERSION,
    HISTORICAL_T_CLOSE_TIMING_VERSION,
    evaluate_config,
    synthesize_missing_corporate_actions_from_adj_factor,
)
from .gates import (
    CRISIS_WINDOWS,
    ETFReplayConfig,
    ETFReplayResult,
    Gate2Result,
    Gate3Result,
    Gate4Result,
    run_gate2,
    run_gate3,
    run_gate4,
    simulate_etf_weights_replay,
)
from .hashing import (
    CASH_SENTINEL_SYMBOL,
    compute_file_sha256,
    compute_logic_sha256,
    compute_weights_sha256,
    resolve_strategy_module_path,
)
from .passport import ETF_PASSPORT_SCHEMA, ETFStrategyPassport
from .passport_verify import PassportVerificationResult, verify_etf_passport
from .periodic import (
    PERIOD_SPEC_SCHEMA_VERSION,
    PeriodicReviewResult,
    load_period_spec,
    longitudinal_board,
    period_spec_digest,
    review_forward_periodically,
    review_strategy_periodically,
    run_periodic_review,
)
from .pipeline import AdmissionCheckOutcome, run_admission_check
from .redteam import (
    DEFAULT_CORE_BASELINE_WEIGHTS,
    REDTEAM_POLICY_SCHEMA,
    CheckResult,
    ParamSpec,
    RedTeamPolicy,
    RedTeamVerdict,
    build_core_baseline_returns,
    load_redteam_policy,
    run_redteam_audit,
)
from .trial_ledger import TrialLedger, TrialRecord

__all__ = [
    "AdmissionCheckOutcome",
    "BUNDLE_KNOWN_AT_TIMING_VERSION",
    "CASH_SENTINEL_SYMBOL",
    "CRISIS_WINDOWS",
    "ETFReplayConfig",
    "ETFReplayResult",
    "ETFStrategyPassport",
    "ETF_PASSPORT_SCHEMA",
    "Gate1Result",
    "Gate2Result",
    "Gate3Result",
    "Gate4Result",
    "HISTORICAL_T_CLOSE_TIMING_VERSION",
    "PERIOD_SPEC_SCHEMA_VERSION",
    "PassportVerificationResult",
    "PeriodicReviewResult",
    "TrialLedger",
    "TrialRecord",
    "compute_file_sha256",
    "compute_logic_sha256",
    "compute_weights_sha256",
    "evaluate_config",
    "load_period_spec",
    "longitudinal_board",
    "period_spec_digest",
    "replay_strategy_weights",
    "resolve_strategy_module_path",
    "review_forward_periodically",
    "review_strategy_periodically",
    "run_admission_check",
    "run_gate1",
    "run_gate2",
    "run_gate3",
    "run_gate4",
    "run_periodic_review",
    "simulate_etf_weights_replay",
    "synthesize_missing_corporate_actions_from_adj_factor",
    "CheckResult",
    "DEFAULT_CORE_BASELINE_WEIGHTS",
    "ParamSpec",
    "REDTEAM_POLICY_SCHEMA",
    "RedTeamPolicy",
    "RedTeamVerdict",
    "build_core_baseline_returns",
    "load_redteam_policy",
    "run_redteam_audit",
    "verify_etf_passport",
]
