"""In-repo ETF strategy admission closed loop (Gate 1-5, TrialLedger, dual-SHA256 passport)."""

from __future__ import annotations

from .causality import Gate1Result, replay_strategy_weights, run_gate1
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
    compute_file_sha256,
    compute_logic_sha256,
    compute_weights_sha256,
    resolve_strategy_module_path,
)
from .passport import ETF_PASSPORT_SCHEMA, ETFStrategyPassport
from .passport_verify import PassportVerificationResult, verify_etf_passport
from .pipeline import AdmissionCheckOutcome, run_admission_check
from .trial_ledger import TrialLedger, TrialRecord

__all__ = [
    "AdmissionCheckOutcome",
    "CRISIS_WINDOWS",
    "ETFReplayConfig",
    "ETFReplayResult",
    "ETFStrategyPassport",
    "ETF_PASSPORT_SCHEMA",
    "Gate1Result",
    "Gate2Result",
    "Gate3Result",
    "Gate4Result",
    "PassportVerificationResult",
    "TrialLedger",
    "TrialRecord",
    "compute_file_sha256",
    "compute_logic_sha256",
    "compute_weights_sha256",
    "replay_strategy_weights",
    "resolve_strategy_module_path",
    "run_admission_check",
    "run_gate1",
    "run_gate2",
    "run_gate3",
    "run_gate4",
    "simulate_etf_weights_replay",
    "verify_etf_passport",
]
