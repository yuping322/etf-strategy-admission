"""Versioned exchange-session calendar used by forward paper.

Forward planning must know T+1 without requiring a future price row.  The
calendar implementation is frozen by the runtime release and its dependency
lock; price bundles remain strictly point-in-time.
"""

from __future__ import annotations

import hashlib

import exchange_calendars as xcals
import pandas as pd

CALENDAR_ID = "XSHG/exchange_calendars/v1"


def sessions(start: str | pd.Timestamp, end: str | pd.Timestamp) -> pd.DatetimeIndex:
    calendar = xcals.get_calendar("XSHG")
    values = calendar.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))
    result = pd.DatetimeIndex(values)
    if result.tz is not None:
        result = result.tz_localize(None)
    return result.normalize()


def calendar_hash(values: pd.DatetimeIndex) -> str:
    payload = "\n".join(pd.Timestamp(value).date().isoformat() for value in values)
    return hashlib.sha256(f"{CALENDAR_ID}\n{payload}".encode()).hexdigest()


def session_on_or_before(value: pd.Timestamp) -> pd.Timestamp | None:
    candidates = sessions(value - pd.Timedelta(days=14), value)
    return pd.Timestamp(candidates[-1]) if len(candidates) else None


def next_session(value: pd.Timestamp) -> pd.Timestamp:
    candidates = sessions(value + pd.Timedelta(days=1), value + pd.Timedelta(days=21))
    if len(candidates) == 0:
        raise ValueError(f"no XSHG session after {value.date()}")
    return pd.Timestamp(candidates[0])
