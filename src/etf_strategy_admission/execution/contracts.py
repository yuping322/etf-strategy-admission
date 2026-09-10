"""Execution result structures."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import pandas as pd


@dataclass(frozen=True)
class ExecutionResult:
    records: pd.DataFrame
    cash_after: float
    holdings_after: Mapping[str, float]
    total_fees: float
    total_filled_notional: float
