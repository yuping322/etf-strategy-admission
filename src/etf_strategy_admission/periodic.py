"""Backward-compatible facade for L1 periodic strategy review."""

from .admission.periodic import (
    PERIOD_SPEC_SCHEMA_VERSION,
    PeriodicReviewResult,
    _parse_strict_bool,
    load_period_spec,
    longitudinal_board,
    period_spec_digest,
    review_forward_periodically,
    review_strategy_periodically,
    run_periodic_review,
)

__all__ = [
    "PERIOD_SPEC_SCHEMA_VERSION",
    "PeriodicReviewResult",
    "_parse_strict_bool",
    "load_period_spec",
    "longitudinal_board",
    "period_spec_digest",
    "review_forward_periodically",
    "review_strategy_periodically",
    "run_periodic_review",
]
