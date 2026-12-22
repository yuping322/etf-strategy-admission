"""Parity tests for L0 declarative strategy capabilities registry."""

from __future__ import annotations

import pytest

from etf_strategy_admission.daily_paper import DEFAULT_STRATEGIES
from etf_strategy_admission.registry_capabilities import (
    DEFAULT_LEGACY_STRATEGIES,
    PRIMARY_DEFAULT_STRATEGY,
    StrategyCapabilities,
    check_profile_weight_cap,
    get_strategy_capabilities,
    is_legacy_strategy,
    required_extra_datasets,
    resolve_default_price_mode,
)


def test_default_legacy_strategies_exact_parity() -> None:
    assert DEFAULT_LEGACY_STRATEGIES == DEFAULT_STRATEGIES
    assert PRIMARY_DEFAULT_STRATEGY == ("etf_momentum_return", "v2", "analysis_v2_v2")
    for strategy_id, version, profile_id in DEFAULT_STRATEGIES:
        caps = get_strategy_capabilities(strategy_id)
        assert is_legacy_strategy(strategy_id) is True
        assert caps.default_version == version
        assert caps.default_profile_id == profile_id


def test_intraday_extra_dataset_parity() -> None:
    intraday_ids = {"etf_momentum_rsrs", "etf_bbi_broad", "etf_industry_rotation"}
    for strategy_id, _, _ in DEFAULT_STRATEGIES:
        expected = ("etf_market_intraday",) if strategy_id in intraday_ids else ()
        assert required_extra_datasets(strategy_id) == expected
        caps = get_strategy_capabilities(strategy_id)
        assert caps.requires_dataset("etf_market_intraday") is (strategy_id in intraday_ids)
    assert required_extra_datasets("etf_custom_new") == ()


def test_default_price_mode_parity() -> None:
    assert resolve_default_price_mode("etf_premium_discount") == "raw"
    assert resolve_default_price_mode("etf_momentum_return") == "hfq"
    assert resolve_default_price_mode("etf_custom_new") == "hfq"
    assert resolve_default_price_mode("etf_custom_new", family="relative_value") == "raw"
    assert (
        resolve_default_price_mode("etf_custom_new", contract_profile_id="relative_value") == "raw"
    )


def test_r2_jk2bt_weight_cap_parity() -> None:
    assert (
        check_profile_weight_cap("etf_momentum_r2", "jk2bt_v1", [0.49, 0.50]) is None
    )
    assert (
        check_profile_weight_cap("etf_momentum_r2", "jk2bt_v1", [0.5 + 1e-13]) is None
    )
    assert (
        check_profile_weight_cap("etf_momentum_r2", "jk2bt_v1", [0.51])
        == "R2_WEIGHT_ABOVE_0_5_JK2BT_V1"
    )
    assert check_profile_weight_cap("etf_momentum_r2", "other_profile", [0.95]) is None
    assert check_profile_weight_cap("etf_momentum_classic", "jk2bt_v1", [0.95]) is None


def test_strategy_meta_capabilities_override() -> None:
    meta = {
        "capabilities": {
            "legacy_default": True,
            "default_price_mode": "raw",
            "extra_required_datasets": ["etf_market_intraday"],
            "max_target_weight_by_profile": {"custom_v1": 0.4},
            "weight_cap_block_codes": {"custom_v1": "CUSTOM_CAP"},
        }
    }
    caps = get_strategy_capabilities("etf_future_strategy", meta)
    assert caps.legacy_default is True
    assert caps.default_price_mode == "raw"
    assert caps.extra_required_datasets == ("etf_market_intraday",)
    assert (
        check_profile_weight_cap("etf_future_strategy", "custom_v1", [0.45], strategy_meta=meta)
        == "CUSTOM_CAP"
    )
    assert (
        check_profile_weight_cap("etf_future_strategy", "custom_v1", [0.35], strategy_meta=meta)
        is None
    )


def test_unknown_strategy_returns_neutral_defaults() -> None:
    caps = get_strategy_capabilities("etf_unknown_strategy")
    assert caps == StrategyCapabilities(strategy_id="etf_unknown_strategy")
    assert is_legacy_strategy("etf_unknown_strategy") is False


def test_invalid_capabilities_rejected() -> None:
    with pytest.raises(ValueError, match="default_price_mode"):
        StrategyCapabilities(strategy_id="x", default_price_mode="adj")
    with pytest.raises(ValueError, match="must be a sequence"):
        get_strategy_capabilities(
            "x", {"capabilities": {"extra_required_datasets": "etf_market_intraday"}}
        )
    with pytest.raises(ValueError, match="must be a mapping"):
        get_strategy_capabilities(
            "x", {"capabilities": {"max_target_weight_by_profile": [0.5]}}
        )
