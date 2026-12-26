"""Fixture wiring used by the first CLI implementation."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from .data.fixture_provider import FixtureProvider
from .registry import (
    StrategyRegistry,
    discover_installed_strategy_registry,
    discover_strategy_registry,
)


def fixture_provider() -> FixtureProvider:
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
                "delisting_date": None,
                "cross_border": False,
                "currency": "CNY",
                "exchange": "SSE",
            },
            {
                "security_code": "512880.SH",
                "listing_date": "2017-01-01",
                "asset_type": "etf",
                "sleeve": "sector_theme",
                "tracking_index_id": "SECURITIES",
                "clone_group_id": "SECURITIES",
                "delisting_date": None,
                "cross_border": False,
                "currency": "CNY",
                "exchange": "SSE",
            },
            {
                "security_code": "511880.SH",
                "listing_date": "2013-01-01",
                "asset_type": "etf",
                "sleeve": "defensive",
                "tracking_index_id": "CASH",
                "clone_group_id": "CASH",
                "delisting_date": None,
                "cross_border": False,
                "currency": "CNY",
                "exchange": "SSE",
            },
        ]
    )
    dates = pd.date_range("2026-01-02", periods=160, freq="B")
    prices = []
    paths = {
        "510300.SH": [4.0 + i * 0.02 for i in range(len(dates))],
        "512880.SH": [1.0 + i * 0.01 for i in range(len(dates))],
        "511880.SH": [100.0 + i * 0.001 for i in range(len(dates))],
    }
    for code, path in paths.items():
        for date, close in zip(dates, path):
            prices.append(
                {
                    "trade_date": date,
                    "security_code": code,
                    "open": close,
                    "close": close,
                    "amount": 10_000_000.0,
                }
            )
    return FixtureProvider(instruments, pd.DataFrame(prices))


def fixture_registry(project_root: Path) -> StrategyRegistry:
    instruments = fixture_provider().instrument_master()
    strategies_dir = project_root / "strategies"
    if strategies_dir.is_dir() and any(strategies_dir.rglob("strategy.yaml")):
        return discover_strategy_registry(project_root, instruments)
    merged = StrategyRegistry()
    installed = discover_installed_strategy_registry(instruments)
    for item in installed.list():
        merged.register(item)
    fixtures_dir = project_root / "tests" / "fixtures" / "strategies"
    if fixtures_dir.is_dir():
        existing = {(item.strategy_id, item.version) for item in merged.list()}
        local_fixtures = discover_strategy_registry(
            project_root, instruments, strategy_root=fixtures_dir
        )
        for item in local_fixtures.list():
            if (item.strategy_id, item.version) not in existing:
                merged.register(item)
    return merged
