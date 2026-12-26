"""Unified rebalance-date predicate shared by runner, backtest, and forward paper flows."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

import pandas as pd

from .parsing import normalize_trade_date, require_trade_date


def should_rebalance_on_date(
    rebalance_config: Mapping[str, Any] | None,
    as_of: pd.Timestamp | str | date,
    previous: pd.Timestamp | str | date | None = None,
    *,
    calendar: pd.DatetimeIndex | None = None,
) -> bool:
    """Determine whether a strategy should rebalance on ``as_of``.

    Mirrors the cadence rules shared across ``runner._should_rebalance``,
    ``portfolio.backtest``, and ``daily_paper._should_rebalance_forward``:

    - Optional ``hold_days`` (>= 1) enforces a minimum elapsed session count
      when ``calendar`` is supplied (otherwise calendar-day delta).
    - ``daily``: always rebalance (subject to ``hold_days``).
    - ``weekly``: optional ``weekday`` using human convention 1=Monday..7=Sunday;
      otherwise rebalances on the first observation or when ISO ``(year, week)`` changes.
    - ``monthly``: rebalances on the first observation or when ``(year, month)`` changes.
    """
    as_of_ts = require_trade_date(as_of, "as_of")
    previous_ts = require_trade_date(previous, "previous") if previous is not None else None
    rebalance = rebalance_config if isinstance(rebalance_config, Mapping) else {}
    cadence = str(rebalance.get("type", "daily"))

    if rebalance.get("hold_days") is not None and previous_ts is not None:
        hold_days = int(rebalance["hold_days"])
        if hold_days < 1:
            raise ValueError("rebalance hold_days must be >= 1")
        if calendar is not None and len(calendar) > 0:
            normalized_cal = normalize_trade_date(pd.DatetimeIndex(calendar))
            elapsed_sessions = int(
                (
                    (normalized_cal > previous_ts)
                    & (normalized_cal <= as_of_ts)
                ).sum()
            )
            if elapsed_sessions < hold_days:
                return False
        elif (as_of_ts - previous_ts).days < hold_days:
            return False

    if cadence == "daily":
        return True
    if cadence == "weekly":
        if rebalance.get("weekday") is not None:
            # Profiles use the human weekday convention 1=Monday ... 7=Sunday.
            target_weekday = int(rebalance["weekday"]) - 1
            if as_of_ts.weekday() != target_weekday:
                return False
        if previous_ts is None:
            return True
        as_of_iso = as_of_ts.isocalendar()
        prev_iso = previous_ts.isocalendar()
        return (as_of_iso.year, as_of_iso.week) != (prev_iso.year, prev_iso.week)
    if cadence == "monthly":
        return previous_ts is None or (as_of_ts.year, as_of_ts.month) != (
            previous_ts.year,
            previous_ts.month,
        )
    raise ValueError(f"unsupported strategy rebalance cadence: {cadence}")


__all__ = ["should_rebalance_on_date"]
