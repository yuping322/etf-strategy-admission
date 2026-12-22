"""Versioned ETF admission rules and the review-only rule compiler.

The rule layer is intentionally data-only.  It consumes Review boards and
emits a long table; it never sees prices, providers or strategy callables.
"""

from __future__ import annotations

from .builder import (
    _compile_family_rows,
    _compile_product_rows,
    compile_evaluation_rule_board,
)
from .compiler import (
    _append_compiled,
    _append_diversifier_pair_rule,
    _family_name,
    _family_name_from_frame,
    _first,
    _first_primary,
    _identities,
    _maximum_value,
    _minimum_value,
    _period_metric,
    _primary_rows,
    _scoped,
    _value,
    _value_at_weight,
    aggregate_rule_results,
    compare,
)
from .definitions import (
    _RESULT_SEVERITY,
    DEFAULT_RULES,
    V2_OR_NEWER_RULE_SETS,
    RuleSet,
    _deep_merge,
    is_v2_or_newer_rules,
    load_rules,
)

__all__ = [
    "DEFAULT_RULES",
    "RuleSet",
    "V2_OR_NEWER_RULE_SETS",
    "_RESULT_SEVERITY",
    "_append_compiled",
    "_append_diversifier_pair_rule",
    "_compile_family_rows",
    "_compile_product_rows",
    "_deep_merge",
    "_family_name",
    "_family_name_from_frame",
    "_first",
    "_first_primary",
    "_identities",
    "_maximum_value",
    "_minimum_value",
    "_period_metric",
    "_primary_rows",
    "_scoped",
    "_value",
    "_value_at_weight",
    "aggregate_rule_results",
    "compare",
    "compile_evaluation_rule_board",
    "is_v2_or_newer_rules",
    "load_rules",
]
