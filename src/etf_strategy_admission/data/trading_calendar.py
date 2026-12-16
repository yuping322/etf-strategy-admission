"""Versioned exchange-session calendar used by forward paper.

Forward planning must know T+1 without requiring a future price row.  The
calendar implementation combines ``exchange_calendars`` XSHG sessions with
versioned, digest-pinned official holiday overrides in
``config/xshg_calendar_overrides.yaml`` (for 2027+ coverage).  Requests beyond
configured coverage fail closed with ``CalendarCoverageError``.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import exchange_calendars as xcals
import pandas as pd
import yaml

OVERRIDE_SCHEMA_VERSION = "xshg_calendar_overrides/1.0"
DEFAULT_OVERRIDES_PATH = (
    Path(__file__).resolve().parents[3] / "config" / "xshg_calendar_overrides.yaml"
)


class CalendarCoverageError(ValueError):
    """Raised when a session lookup exceeds covered XSHG calendar bounds."""


@dataclass(frozen=True)
class CalendarOverrides:
    path: Path
    coverage_start: pd.Timestamp
    coverage_end: pd.Timestamp
    extra_holidays: frozenset[pd.Timestamp]
    extra_sessions: frozenset[pd.Timestamp]
    digest: str
    source_evidence: str


def _resolve_overrides_path(overrides_path: str | Path | None = None) -> Path | None:
    if overrides_path is not None:
        resolved = Path(overrides_path).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"calendar overrides file not found: {resolved}")
        return resolved
    env_path = os.environ.get("ETF_XSHG_CALENDAR_OVERRIDES", "").strip()
    if env_path:
        resolved = Path(env_path).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"calendar overrides file not found: {resolved}")
        return resolved
    return DEFAULT_OVERRIDES_PATH if DEFAULT_OVERRIDES_PATH.is_file() else None


@lru_cache(maxsize=8)
def _load_overrides_cached(resolved_path: str) -> CalendarOverrides:
    path = Path(resolved_path)
    raw_bytes = path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    raw = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != OVERRIDE_SCHEMA_VERSION:
        raise ValueError(f"unsupported calendar overrides schema in {path}")
    if str(raw.get("exchange", "")) != "XSHG":
        raise ValueError(f"calendar overrides exchange must be XSHG in {path}")
    coverage_start = pd.Timestamp(str(raw["coverage_start"])).normalize()
    coverage_end = pd.Timestamp(str(raw["coverage_end"])).normalize()
    if coverage_start > coverage_end:
        raise ValueError("calendar overrides coverage_start must be <= coverage_end")
    extra_holidays = frozenset(
        pd.Timestamp(str(item)).normalize() for item in (raw.get("extra_holidays") or [])
    )
    extra_sessions = frozenset(
        pd.Timestamp(str(item)).normalize() for item in (raw.get("extra_sessions") or [])
    )
    overlap = extra_holidays & extra_sessions
    if overlap:
        raise ValueError(
            f"calendar overrides contain dates in both extra_holidays and extra_sessions: "
            f"{sorted(d.date().isoformat() for d in overlap)}"
        )
    return CalendarOverrides(
        path=path,
        coverage_start=coverage_start,
        coverage_end=coverage_end,
        extra_holidays=extra_holidays,
        extra_sessions=extra_sessions,
        digest=digest,
        source_evidence=str(raw.get("source_evidence", "")),
    )


def load_calendar_overrides(
    overrides_path: str | Path | None = None,
) -> CalendarOverrides | None:
    path = _resolve_overrides_path(overrides_path)
    if path is None:
        return None
    return _load_overrides_cached(str(path))


def calendar_id(overrides_path: str | Path | None = None) -> str:
    overrides = load_calendar_overrides(overrides_path)
    if overrides is None:
        return "XSHG/exchange_calendars/v1"
    return f"XSHG/exchange_calendars/v2+{overrides.digest[:8]}"


CALENDAR_ID = calendar_id()


def calendar_coverage_bounds(
    overrides_path: str | Path | None = None,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    calendar = xcals.get_calendar("XSHG")
    first_session = pd.Timestamp(calendar.first_session).tz_localize(None).normalize()
    last_session = pd.Timestamp(calendar.last_session).tz_localize(None).normalize()
    overrides = load_calendar_overrides(overrides_path)
    if overrides is not None:
        last_session = max(last_session, overrides.coverage_end)
    return first_session, last_session


def _normalize_ts(value: str | pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if pd.isna(ts):
        raise ValueError(f"invalid calendar timestamp: {value!r}")
    if ts.tzinfo is not None:
        ts = ts.tz_convert("Asia/Shanghai").tz_localize(None)
    return ts.normalize()


def sessions(
    start: str | pd.Timestamp,
    end: str | pd.Timestamp,
    *,
    overrides_path: str | Path | None = None,
    strict_coverage: bool = False,
) -> pd.DatetimeIndex:
    calendar = xcals.get_calendar("XSHG")
    overrides = load_calendar_overrides(overrides_path)
    start_ts = _normalize_ts(start)
    end_ts = _normalize_ts(end)
    if start_ts > end_ts:
        return pd.DatetimeIndex([])

    base_first = pd.Timestamp(calendar.first_session).tz_localize(None).normalize()
    base_last = pd.Timestamp(calendar.last_session).tz_localize(None).normalize()
    max_covered = max(base_last, overrides.coverage_end) if overrides is not None else base_last

    if strict_coverage and end_ts > max_covered:
        raise CalendarCoverageError(
            f"requested XSHG session end {end_ts.date()} exceeds calendar coverage "
            f"{max_covered.date()}"
        )

    parts: list[pd.DatetimeIndex] = []
    base_start = max(start_ts, base_first)
    base_end = min(end_ts, base_last)
    if base_start <= base_end:
        values = calendar.sessions_in_range(base_start, base_end)
        base_idx = pd.DatetimeIndex(values)
        if base_idx.tz is not None:
            base_idx = base_idx.tz_localize(None)
        parts.append(base_idx.normalize())

    if overrides is not None:
        # Extrapolate weekdays via bdate_range strictly AFTER base_last so
        # historical statutory holidays in exchange_calendars are never resurrected.
        ext_start = max(start_ts, overrides.coverage_start, base_last + pd.Timedelta(days=1))
        ext_end = min(end_ts, overrides.coverage_end)
        if ext_start <= ext_end:
            weekdays = pd.bdate_range(ext_start, ext_end)
            session_set = set(weekdays) - set(overrides.extra_holidays)
            if session_set:
                parts.append(pd.DatetimeIndex(sorted(session_set)))

        ov_start = max(start_ts, overrides.coverage_start)
        ov_end = min(end_ts, overrides.coverage_end)
        if ov_start <= ov_end and overrides.extra_sessions:
            explicit_extra = [
                extra for extra in overrides.extra_sessions if ov_start <= extra <= ov_end
            ]
            if explicit_extra:
                parts.append(pd.DatetimeIndex(sorted(explicit_extra)))

    if not parts:
        return pd.DatetimeIndex([])
    combined = parts[0]
    for part in parts[1:]:
        combined = combined.union(part)
    # Apply explicit extra_holidays even if overlapping base_first..coverage_end
    if overrides is not None and overrides.extra_holidays:
        combined = combined.difference(pd.DatetimeIndex(sorted(overrides.extra_holidays)))
    return pd.DatetimeIndex(sorted(combined))


def calendar_hash(
    values: pd.DatetimeIndex,
    *,
    overrides_path: str | Path | None = None,
) -> str:
    cid = calendar_id(overrides_path)
    payload = "\n".join(pd.Timestamp(value).date().isoformat() for value in values)
    return hashlib.sha256(f"{cid}\n{payload}".encode()).hexdigest()


def session_on_or_before(
    value: pd.Timestamp,
    *,
    overrides_path: str | Path | None = None,
) -> pd.Timestamp:
    ts = _normalize_ts(value)
    first_covered, max_covered = calendar_coverage_bounds(overrides_path)
    if ts < first_covered or ts > max_covered:
        raise CalendarCoverageError(
            f"requested XSHG session {ts.date()} is outside calendar coverage "
            f"[{first_covered.date()}, {max_covered.date()}]"
        )
    candidates = sessions(
        max(ts - pd.Timedelta(days=21), first_covered),
        ts,
        overrides_path=overrides_path,
        strict_coverage=True,
    )
    if len(candidates) == 0:
        raise CalendarCoverageError(
            f"no XSHG session on or before {ts.date()} within calendar coverage "
            f"[{first_covered.date()}, {max_covered.date()}]"
        )
    return pd.Timestamp(candidates[-1])


def next_session(
    value: pd.Timestamp,
    *,
    overrides_path: str | Path | None = None,
) -> pd.Timestamp:
    ts = _normalize_ts(value)
    _, max_covered = calendar_coverage_bounds(overrides_path)
    if ts >= max_covered:
        raise CalendarCoverageError(
            f"no XSHG session after {ts.date()} within calendar coverage {max_covered.date()}"
        )
    candidates = sessions(
        ts + pd.Timedelta(days=1),
        min(ts + pd.Timedelta(days=21), max_covered),
        overrides_path=overrides_path,
    )
    if len(candidates) == 0:
        raise CalendarCoverageError(
            f"no XSHG session after {ts.date()} within calendar coverage {max_covered.date()}"
        )
    return pd.Timestamp(candidates[0])
