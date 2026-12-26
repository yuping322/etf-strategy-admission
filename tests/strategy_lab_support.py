"""Helpers for tests marked ``requires_strategy_lab``."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import pandas as pd

from etf_strategy_admission.registry import (
    RegisteredStrategy,
    StrategyRegistry,
    discover_installed_strategy_registry,
)


@lru_cache(maxsize=1)
def installed_lab_registry() -> StrategyRegistry:
    """Return the cached registry loaded from installed ``etf-strategy-lab`` entry points."""
    return discover_installed_strategy_registry(pd.DataFrame())


def strategy_bundle_dir(strategy_id: str, version: str = "v1") -> Path:
    """Return the installed bundle directory for a strategy ID in ``etf-strategy-lab``."""
    reg = installed_lab_registry()
    item: RegisteredStrategy
    try:
        item = reg.resolve(strategy_id, version)
    except KeyError:
        matches = [entry for entry in reg.list() if entry.strategy_id == strategy_id]
        if not matches:
            raise
        item = matches[0]
    assert item.bundle_root is not None
    return item.bundle_root
