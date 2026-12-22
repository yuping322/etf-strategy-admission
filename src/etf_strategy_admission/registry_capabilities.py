"""Declarative strategy capabilities registry (L0 compatibility layer).

Centralizes strategy-specific compatibility flags that were previously hardcoded
as string literals across core modules (``daily_paper.py``, ``runner.py``,
``portfolio/backtest.py``, and ``cli.py``).

Resolution order:
1. Optional ``capabilities`` mapping inside ``strategy_meta`` (from ``strategy.yaml``).
2. Authoritative built-in compatibility table ``_BUILTIN_CAPABILITIES``.
3. Neutral default ``StrategyCapabilities(strategy_id=strategy_id)``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

_VALID_PRICE_MODES = frozenset({"raw", "hfq"})
_RELATIVE_VALUE_FAMILY = "relative_value"


@dataclass(frozen=True)
class StrategyCapabilities:
    """Immutable declarative capability flags for a single strategy ID."""

    strategy_id: str
    legacy_default: bool = False
    default_version: str = ""
    default_profile_id: str = ""
    extra_required_datasets: tuple[str, ...] = ()
    default_price_mode: str = "hfq"
    max_target_weight_by_profile: tuple[tuple[str, float], ...] = ()
    weight_cap_block_codes: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.default_price_mode not in _VALID_PRICE_MODES:
            raise ValueError(
                f"unsupported default_price_mode for {self.strategy_id!r}: "
                f"{self.default_price_mode!r}"
            )

    def requires_dataset(self, dataset: str) -> bool:
        """Return True if the strategy requires ``dataset`` beyond profile declarations."""
        return dataset in self.extra_required_datasets

    def max_weight_for_profile(self, profile_id: str) -> float | None:
        """Return the legacy per-position max weight cap for ``profile_id``, if any."""
        for key, value in self.max_target_weight_by_profile:
            if key == profile_id:
                return value
        return None

    def weight_cap_block_code(self, profile_id: str) -> str | None:
        """Return the block code emitted when ``profile_id`` exceeds its weight cap."""
        for key, code in self.weight_cap_block_codes:
            if key == profile_id:
                return code
        return None


# Exact order preserved to match daily_paper.DEFAULT_STRATEGIES at commit c247b91.
DEFAULT_LEGACY_STRATEGIES: tuple[tuple[str, str, str], ...] = (
    ("etf_momentum_return", "v2", "analysis_v2_v2"),
    ("etf_momentum_classic", "v1", "jk2bt_v1"),
    ("etf_momentum_r2", "v1", "jk2bt_v1"),
    ("etf_epo_lowcorr", "v1", "jk2bt_v1"),
    ("etf_premium_discount", "v1", "jk2bt_v1"),
    ("etf_momentum_rsrs", "v1", "jk2bt_v1"),
    ("etf_bbi_broad", "v1", "jk2bt_v1"),
    ("etf_industry_rotation", "v1", "jk2bt_v1"),
)

PRIMARY_DEFAULT_STRATEGY: tuple[str, str, str] = DEFAULT_LEGACY_STRATEGIES[0]

_BUILTIN_CAPABILITIES: dict[str, StrategyCapabilities] = {
    "etf_momentum_return": StrategyCapabilities(
        strategy_id="etf_momentum_return",
        legacy_default=True,
        default_version="v2",
        default_profile_id="analysis_v2_v2",
    ),
    "etf_momentum_classic": StrategyCapabilities(
        strategy_id="etf_momentum_classic",
        legacy_default=True,
        default_version="v1",
        default_profile_id="jk2bt_v1",
    ),
    "etf_momentum_r2": StrategyCapabilities(
        strategy_id="etf_momentum_r2",
        legacy_default=True,
        default_version="v1",
        default_profile_id="jk2bt_v1",
        max_target_weight_by_profile=(("jk2bt_v1", 0.5),),
        weight_cap_block_codes=(("jk2bt_v1", "R2_WEIGHT_ABOVE_0_5_JK2BT_V1"),),
    ),
    "etf_epo_lowcorr": StrategyCapabilities(
        strategy_id="etf_epo_lowcorr",
        legacy_default=True,
        default_version="v1",
        default_profile_id="jk2bt_v1",
    ),
    "etf_premium_discount": StrategyCapabilities(
        strategy_id="etf_premium_discount",
        legacy_default=True,
        default_version="v1",
        default_profile_id="jk2bt_v1",
        default_price_mode="raw",
    ),
    "etf_momentum_rsrs": StrategyCapabilities(
        strategy_id="etf_momentum_rsrs",
        legacy_default=True,
        default_version="v1",
        default_profile_id="jk2bt_v1",
        extra_required_datasets=("etf_market_intraday",),
    ),
    "etf_bbi_broad": StrategyCapabilities(
        strategy_id="etf_bbi_broad",
        legacy_default=True,
        default_version="v1",
        default_profile_id="jk2bt_v1",
        extra_required_datasets=("etf_market_intraday",),
    ),
    "etf_industry_rotation": StrategyCapabilities(
        strategy_id="etf_industry_rotation",
        legacy_default=True,
        default_version="v1",
        default_profile_id="jk2bt_v1",
        extra_required_datasets=("etf_market_intraday",),
    ),
}


def _extract_str_tuple(raw: Any, *, field_name: str, strategy_id: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str) or not isinstance(raw, Iterable):
        raise ValueError(f"capabilities.{field_name} for {strategy_id!r} must be a sequence")
    return tuple(str(item) for item in raw if str(item))


def _extract_float_pairs(
    raw: Any, *, field_name: str, strategy_id: str
) -> tuple[tuple[str, float], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        raise ValueError(f"capabilities.{field_name} for {strategy_id!r} must be a mapping")
    return tuple(sorted((str(k), float(v)) for k, v in raw.items()))


def _extract_str_pairs(
    raw: Any, *, field_name: str, strategy_id: str
) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        raise ValueError(f"capabilities.{field_name} for {strategy_id!r} must be a mapping")
    return tuple(sorted((str(k), str(v)) for k, v in raw.items()))


def get_strategy_capabilities(
    strategy_id: str,
    strategy_meta: Mapping[str, Any] | None = None,
) -> StrategyCapabilities:
    """Resolve ``StrategyCapabilities`` for ``strategy_id``.

    When ``strategy_meta`` contains a ``capabilities`` mapping (e.g. declared in
    ``strategy.yaml``), its explicitly provided keys override the built-in
    compatibility defaults.
    """
    base = _BUILTIN_CAPABILITIES.get(strategy_id, StrategyCapabilities(strategy_id=strategy_id))
    if not isinstance(strategy_meta, Mapping):
        return base
    declared = strategy_meta.get("capabilities")
    if not isinstance(declared, Mapping):
        return base

    legacy_default = (
        bool(declared["legacy_default"])
        if "legacy_default" in declared
        else base.legacy_default
    )
    default_version = (
        str(declared["default_version"])
        if "default_version" in declared
        else base.default_version
    )
    default_profile_id = (
        str(declared["default_profile_id"])
        if "default_profile_id" in declared
        else base.default_profile_id
    )
    extra_required_datasets = (
        _extract_str_tuple(
            declared["extra_required_datasets"],
            field_name="extra_required_datasets",
            strategy_id=strategy_id,
        )
        if "extra_required_datasets" in declared
        else base.extra_required_datasets
    )
    default_price_mode = (
        str(declared["default_price_mode"]).strip().lower()
        if "default_price_mode" in declared
        else base.default_price_mode
    )
    max_target_weight_by_profile = (
        _extract_float_pairs(
            declared["max_target_weight_by_profile"],
            field_name="max_target_weight_by_profile",
            strategy_id=strategy_id,
        )
        if "max_target_weight_by_profile" in declared
        else base.max_target_weight_by_profile
    )
    weight_cap_block_codes = (
        _extract_str_pairs(
            declared["weight_cap_block_codes"],
            field_name="weight_cap_block_codes",
            strategy_id=strategy_id,
        )
        if "weight_cap_block_codes" in declared
        else base.weight_cap_block_codes
    )
    return StrategyCapabilities(
        strategy_id=strategy_id,
        legacy_default=legacy_default,
        default_version=default_version,
        default_profile_id=default_profile_id,
        extra_required_datasets=extra_required_datasets,
        default_price_mode=default_price_mode,
        max_target_weight_by_profile=max_target_weight_by_profile,
        weight_cap_block_codes=weight_cap_block_codes,
    )


def is_legacy_strategy(
    strategy_id: str,
    strategy_meta: Mapping[str, Any] | None = None,
) -> bool:
    """Return True if ``strategy_id`` is part of the legacy default strategy set."""
    return get_strategy_capabilities(strategy_id, strategy_meta).legacy_default


def required_extra_datasets(
    strategy_id: str,
    strategy_meta: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return extra required dataset names beyond the profile declaration."""
    return get_strategy_capabilities(strategy_id, strategy_meta).extra_required_datasets


def resolve_default_price_mode(
    strategy_id: str,
    *,
    family: str = "",
    contract_profile_id: str = "",
    strategy_meta: Mapping[str, Any] | None = None,
) -> str:
    """Resolve the fallback price mode (``'raw'`` or ``'hfq'``) when not set on profile."""
    if contract_profile_id == _RELATIVE_VALUE_FAMILY or family == _RELATIVE_VALUE_FAMILY:
        return "raw"
    return get_strategy_capabilities(strategy_id, strategy_meta).default_price_mode


def check_profile_weight_cap(
    strategy_id: str,
    profile_id: str,
    target_weights: Iterable[float],
    *,
    strategy_meta: Mapping[str, Any] | None = None,
    tol: float = 1e-12,
) -> str | None:
    """Return a block code if any finite target weight exceeds the profile's legacy cap."""
    caps = get_strategy_capabilities(strategy_id, strategy_meta)
    cap = caps.max_weight_for_profile(profile_id)
    if cap is None:
        return None
    limit = cap + tol
    if any(weight > limit for weight in target_weights):
        return caps.weight_cap_block_code(profile_id) or (
            f"WEIGHT_CAP_EXCEEDED:{strategy_id}:{profile_id}"
        )
    return None
