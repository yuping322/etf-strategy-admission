#!/usr/bin/env python3
"""Extract source-side JK2BT signals against a frozen Parquet input.

This is an evidence-machine utility.  It does not run the admission engine
or produce PnL approval.  The compatibility bridge is explicit so that the
source call capture remains reproducible even when the source checkout is
being reviewed.  Every market-data loader used by the source runner is
overridden to read the frozen input Parquet; no network/cache data is allowed
to silently enter a source-equivalence run.
Run it with a Python environment that contains the JK2BT runtime plus
``backtrader`` and a Parquet engine; those are intentionally not admission
runtime dependencies.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from datetime import time as dt_time
from numbers import Integral
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_revision(root: Path) -> str | None:
    """Return the source checkout revision when it is available."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def _git_worktree_dirty(root: Path) -> bool | None:
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain",
                "--",
                "jk2bt/core/runner.py",
                "jk2bt/core/strategy_base.py",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return bool(result.stdout.strip())


def _load_frames(path: Path) -> dict[str, pd.DataFrame]:
    frame = pd.read_parquet(path)
    required = {"trade_date", "security_code", "open", "close", "amount"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"source input missing columns: {sorted(missing)}")
    frame = frame.copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
    frame = frame.dropna(subset=["trade_date", "security_code"])
    frame["security_code"] = frame["security_code"].astype(str)
    frames: dict[str, pd.DataFrame] = {}
    for code, group in frame.groupby("security_code", sort=True):
        data = group.rename(columns={"trade_date": "datetime"})
        if "volume" not in data:
            if "amount" not in data:
                raise ValueError(f"source input missing volume/amount for {code}")
            data["volume"] = data["amount"]
        if "high" not in data:
            data["high"] = data["close"]
        if "low" not in data:
            data["low"] = data["close"]
        # Keep optional NAV data in the frozen feed.  It is used only by the
        # source-side get_extras compatibility shim; it never enters the
        # admission accounting path.
        columns = ["datetime", "open", "high", "low", "close", "volume"]
        if "amount" in data:
            columns.append("amount")
        if "unit_net_value" in data:
            columns.append("unit_net_value")
        elif "nav" in data:
            data = data.rename(columns={"nav": "unit_net_value"})
            columns.append("unit_net_value")
        data = data[columns]
        frames[code] = data.sort_values("datetime").set_index("datetime")
    return frames


def _input_frequency(frames: dict[str, pd.DataFrame]) -> str:
    """Classify a frozen input without guessing a bar frequency."""
    if not frames:
        return "empty"
    frame_has_intraday = [
        any(
            pd.Timestamp(timestamp) != pd.Timestamp(timestamp).normalize()
            for timestamp in frame.index
        )
        for frame in frames.values()
    ]
    if not any(frame_has_intraday):
        return "daily"
    return "intraday" if all(frame_has_intraday) else "mixed"


def _declared_source_frequency(path: Path) -> str | None:
    """Read the active intraday frequency requirement from a source file.

    This is intentionally a narrow preflight check.  It does not rewrite the
    strategy's unit and therefore cannot turn daily data into a false
    intraday-equivalence run.
    """
    text = path.read_text(encoding="utf-8")
    active_text = "\n".join(line.split("#", maxsplit=1)[0] for line in text.splitlines())
    match = re.search(r"^\s*g\.unit\s*=\s*['\"]([^'\"]+)['\"]", text, re.MULTILINE)
    if match:
        return match.group(1)
    units = re.findall(
        r"(?:attribute_history|get_bars)\s*\([^\n]*?['\"](\d+m)['\"]",
        active_text,
    )
    return units[0] if units else None


_MORNING_START = dt_time(9, 30)
_MORNING_END = dt_time(11, 30)
_AFTERNOON_START = dt_time(13, 0)
_AFTERNOON_END = dt_time(15, 0)


def _frequency_minutes_value(unit: str) -> int | None:
    normalized = str(unit).lower().strip()
    if normalized in {"1d", "daily", "d"}:
        return None
    match = re.fullmatch(r"(\d+)m", normalized)
    if match is None:
        raise ValueError(f"unsupported frozen source bar unit: {unit}")
    return int(match.group(1))


def _align_session_bar_start(index: pd.DatetimeIndex, minutes: int) -> pd.Series:
    """Align intraday timestamps to standard Chinese A-share session buckets.

    For 30m bars this produces exactly 8 buckets per trading day:
    09:30, 10:00, 10:30, 11:00 (clamping 11:30 into 11:00) and
    13:00, 13:30, 14:00, 14:30 (clamping 15:00 into 14:30).
    """
    max_bucket_idx = max(0, (120 - 1) // minutes)
    bar_start = pd.Series(pd.NaT, index=index, dtype="datetime64[ns]")
    if len(index) == 0:
        return bar_start
    session_date = index.normalize()
    times = index.time

    morning = (times >= _MORNING_START) & (times <= _MORNING_END)
    if morning.any():
        morning_index = index[morning]
        morning_anchor = session_date[morning] + pd.Timedelta(hours=9, minutes=30)
        morning_offset = (morning_index - morning_anchor).total_seconds() // 60
        morning_bucket = np.minimum((morning_offset // minutes).astype(int), max_bucket_idx)
        bar_start.loc[morning_index] = morning_anchor + pd.to_timedelta(
            morning_bucket * minutes, unit="m"
        )

    afternoon = (times >= _AFTERNOON_START) & (times <= _AFTERNOON_END)
    if afternoon.any():
        afternoon_index = index[afternoon]
        afternoon_anchor = session_date[afternoon] + pd.Timedelta(hours=13)
        afternoon_offset = (afternoon_index - afternoon_anchor).total_seconds() // 60
        afternoon_bucket = np.minimum((afternoon_offset // minutes).astype(int), max_bucket_idx)
        bar_start.loc[afternoon_index] = afternoon_anchor + pd.to_timedelta(
            afternoon_bucket * minutes, unit="m"
        )

    return bar_start


def _daily_frame_from_table(
    frame: pd.DataFrame,
    cutoff: pd.Timestamp,
    include_now: bool,
) -> pd.DataFrame:
    """Build daily OHLCV bars up to cutoff without same-day lookahead."""
    if frame.empty:
        return frame.copy()
    cutoff_ts = pd.Timestamp(cutoff)
    cutoff_day = cutoff_ts.normalize()
    is_daily_indexed = bool((frame.index == frame.index.normalize()).all())
    if not include_now:
        # Strictly prior completed sessions only — prevents intraday cutoff (e.g.
        # 2026-01-05 10:00) from leaking 2026-01-05 00:00 daily close or partial bars.
        selected = frame.loc[frame.index < cutoff_day]
    elif is_daily_indexed:
        if cutoff_ts != cutoff_day and cutoff_ts.time() < _AFTERNOON_END:
            selected = frame.loc[frame.index < cutoff_day]
        else:
            selected = frame.loc[frame.index <= cutoff_day]
    else:
        selected = frame.loc[frame.index <= cutoff_ts]
    if selected.empty:
        return selected.copy()
    grouped = selected.assign(_session=selected.index.normalize()).groupby(
        "_session", sort=True
    )
    result = grouped.agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        amount=("amount", "sum") if "amount" in selected else ("volume", "sum"),
    )
    result.index.name = "datetime"
    return result


def _intraday_frame_from_table(
    frame: pd.DataFrame,
    cutoff: pd.Timestamp,
    unit: str,
    include_now: bool,
) -> pd.DataFrame:
    minutes = _frequency_minutes_value(unit)
    if minutes is None:
        return _daily_frame_from_table(frame, cutoff, include_now)
    cutoff_ts = pd.Timestamp(cutoff)
    selected = frame.loc[
        frame.index <= cutoff_ts if include_now else frame.index < cutoff_ts
    ]
    if selected.empty:
        return selected.copy()
    timestamps = pd.DatetimeIndex(selected.index).sort_values().unique()
    spacing = (
        pd.Series(timestamps).diff().dropna().dt.total_seconds().div(60).median()
        if len(timestamps) > 1
        else None
    )
    if spacing is not None and float(spacing) >= minutes:
        return selected.copy()
    working = selected.sort_index().copy()
    working["_bar_start"] = _align_session_bar_start(
        pd.DatetimeIndex(working.index), minutes
    )
    working = working.dropna(subset=["_bar_start"])
    if working.empty:
        return working.drop(columns=["_bar_start"])
    grouped = working.groupby("_bar_start", sort=True)
    aggregations: dict[str, tuple[str, str]] = {
        "open": ("open", "first"),
        "high": ("high", "max"),
        "low": ("low", "min"),
        "close": ("close", "last"),
        "volume": ("volume", "sum"),
    }
    if "amount" in working:
        aggregations["amount"] = ("amount", "sum")
    result = grouped.agg(**aggregations)
    result.index.name = "datetime"
    return result


def _run(args: argparse.Namespace) -> dict[str, Any]:
    source_root = args.source_root.resolve()
    frames = _load_frames(args.input)
    codes = args.codes or sorted(frames)
    available_bares = {code.split(".", maxsplit=1)[0] for code in frames}
    missing = sorted(
        {
            code
            for code in codes
            if code not in frames and code.split(".", maxsplit=1)[0] not in available_bares
        }
    )
    input_frequency = _input_frequency(frames)
    required_frequency = _declared_source_frequency(args.strategy_file)
    requested_frequency = str(args.frequency).lower().strip()
    intraday_codes = {
        code
        for code, frame in frames.items()
        if any(
            pd.Timestamp(timestamp) != pd.Timestamp(timestamp).normalize()
            for timestamp in frame.index
        )
    }
    intraday_bares = {code.split(".", maxsplit=1)[0] for code in intraday_codes}
    missing_intraday = sorted(
        {
            code
            for code in codes
            if code.split(".", maxsplit=1)[0] not in intraday_bares
        }
    )
    preflight_error: str | None = None
    if missing:
        preflight_error = (
            "source_input_codes_missing: "
            f"{len(missing)} requested codes are absent from frozen input; "
            f"sample={missing[:10]}"
        )
    if (
        required_frequency is not None
        and str(required_frequency).lower() not in {"1d", "daily", "d"}
        and input_frequency != "intraday"
    ):
        preflight_error = (
            "source_intraday_frequency_required: "
            f"strategy_unit={required_frequency}, input_frequency={input_frequency}; "
            "provide a frozen intraday source input before running equivalence"
        )
    if preflight_error is None and required_frequency is not None:
        if str(required_frequency).lower() not in {"1d", "daily", "d"} and missing_intraday:
            preflight_error = (
                "source_intraday_coverage_missing: "
                f"{len(missing_intraday)} requested codes have no intraday bars; "
                f"sample={missing_intraday[:10]}"
            )
    if preflight_error is None and required_frequency is not None:
        declared = str(required_frequency).lower().strip()
        if declared not in {"1d", "daily", "d"} and requested_frequency != declared:
            preflight_error = (
                "source_runner_frequency_mismatch: "
                f"strategy_unit={required_frequency}, runner_frequency={args.frequency}; "
                "the runner frequency must match the source declaration"
            )

    # Do not import the optional JK2BT runtime until the immutable input has
    # passed the frequency preflight.  A missing source-runtime dependency must
    # not hide the more fundamental absence of intraday evidence.
    sys.path.insert(0, str(source_root))
    if preflight_error is None:
        import jk2bt.core.runner as runner  # type: ignore[import-not-found]
        from jk2bt.core.strategy_wrapper import (  # type: ignore[import-not-found]
            _get_current_strategy as wrapper_get_current_strategy,
        )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.output.exists():
        raise FileExistsError(
            f"refusing to overwrite immutable source signal output: {args.output}"
        )
    if preflight_error is not None:
        run_log = args.output.with_suffix(".run.log")
        run_log.write_text("", encoding="utf-8")
        payload = {
            "schema_version": "jk2bt_source_signal_export/1.0",
            "strategy_id": args.strategy_id,
            "source_path": str(args.strategy_file),
            "source_sha256": _sha256(args.strategy_file),
            "source_input_path": str(args.input),
            "source_input_sha256": _sha256(args.input),
            "source_root": str(source_root),
            "source_git_revision": _git_revision(source_root),
            "source_runner_worktree_dirty": _git_worktree_dirty(source_root),
            "start": args.start,
            "end": args.end,
            "input_frequency": input_frequency,
            "declared_source_frequency": required_frequency,
            "runner_frequency": args.frequency,
            "intraday_code_count": len(intraday_codes),
            "missing_intraday_codes": missing_intraday,
            "missing_input_codes": missing,
            "data_provider": args.data_provider,
            "data_version": args.data_version,
            "timeout_seconds": args.timeout_seconds,
            "python_hash_seed": os.environ.get("PYTHONHASHSEED"),
            "compatibility_shim": (
                "source_frequency_preflight_v1+"
                "frozen_minute_loader_v1+"
                "frozen_get_bars_bbi_v1+"
                "joinquant_positional_series_v1"
            ),
            "human_review_required": True,
            "execution_status": "BLOCK",
            "execution_error": preflight_error,
            "error_line_count": 1,
            "error_lines_sample": [preflight_error],
            "empty_history_request_count": 0,
            "empty_history_requests_sample": [],
            "compatibility_debug_sample": [],
            "captures": [],
            "nav_len": None,
            "pnl_pct": None,
            "run_log": str(run_log),
        }
        args.output.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return payload

    import backtrader as bt

    class JoinQuantSeries(pd.Series):
        @property
        def _constructor(self):  # type: ignore[override]
            return JoinQuantSeries

        def __getitem__(self, key: Any) -> Any:
            # A large amount of legacy JoinQuant code uses negative integer
            # indexing on the result of history/attribute_history.  Modern
            # pandas treats that as a label lookup, while JoinQuant treated it
            # positionally.  Keep the compatibility local to source evidence.
            if isinstance(key, Integral) and key not in self.index:
                return self.iloc[int(key)]
            return super().__getitem__(key)

    class JoinQuantFrame(pd.DataFrame):
        @property
        def _constructor(self):  # type: ignore[override]
            return JoinQuantFrame

        @property
        def _constructor_sliced(self):  # type: ignore[override]
            return JoinQuantSeries

    def compat_frame(frame: pd.DataFrame) -> JoinQuantFrame:
        return JoinQuantFrame(frame)

    # The source runner and wrapper currently keep separate strategy pointers.
    runner._get_current_strategy = wrapper_get_current_strategy
    empty_history_requests: list[dict[str, Any]] = []
    shim_debug: list[dict[str, Any]] = []

    def current_feed(security: str):
        strategy = wrapper_get_current_strategy()
        if strategy is None:
            return None
        aliases = [security]
        if isinstance(security, str) and "." in security:
            bare, exchange = security.split(".", maxsplit=1)
            aliases.append(bare)
            exchange_alias = {
                "XSHG": f"{bare}.SH",
                "XSHE": f"{bare}.SZ",
                "SH": f"{bare}.XSHG",
                "SZ": f"{bare}.XSHE",
            }.get(exchange)
            if exchange_alias:
                aliases.append(exchange_alias)
        return next((data for data in strategy.datas if data._name in aliases), None)

    def resolve_input_key(security: str) -> str | None:
        bare = security.split(".", maxsplit=1)[0]
        return next(
            (key for key in frames if key == security or key.split(".", maxsplit=1)[0] == bare),
            None,
        )

    def _frequency_minutes(unit: str) -> int | None:
        return _frequency_minutes_value(unit)

    def _daily_frame(source_key: str, cutoff: pd.Timestamp, include_now: bool) -> pd.DataFrame:
        return _daily_frame_from_table(frames[source_key], cutoff, include_now)

    def _intraday_frame(
        source_key: str,
        cutoff: pd.Timestamp,
        unit: str,
        include_now: bool,
    ) -> pd.DataFrame:
        return _intraday_frame_from_table(frames[source_key], cutoff, unit, include_now)

    def _clamped_cutoff(requested_end: Any = None) -> pd.Timestamp:
        strategy = wrapper_get_current_strategy()
        current_dt = (
            pd.Timestamp(strategy.current_dt)
            if strategy is not None and strategy.current_dt is not None
            else None
        )
        if requested_end is not None:
            req_ts = pd.Timestamp(requested_end)
            return min(req_ts, current_dt) if current_dt is not None else req_ts
        return current_dt if current_dt is not None else pd.Timestamp(args.start)

    def get_bars_frozen(
        security: str,
        count: int,
        unit: str = "1d",
        fields: list[str] | None = None,
        include_now: bool = False,
        end_dt: Any = None,
        **kwargs: Any,
    ) -> pd.DataFrame:
        del kwargs
        source_key = resolve_input_key(security)
        if source_key is None:
            return pd.DataFrame(columns=fields or ["close"])
        cutoff = _clamped_cutoff(end_dt)
        if _frequency_minutes(unit) is None:
            result = _daily_frame(source_key, cutoff, include_now)
        else:
            result = _intraday_frame(source_key, cutoff, unit, include_now)
        requested = fields or ["open", "high", "low", "close", "volume"]
        output = result.copy()
        if "money" in requested and "amount" not in output and "close" in output:
            output["money"] = output["close"] * output["volume"]
        for field in requested:
            if field not in output:
                output[field] = float("nan")
        # JoinQuant's history/get_bars frames support positional integer
        # access (many legacy source files use ``series[-1]``/``df[0]``).
        # A DatetimeIndex would turn those into label lookups under modern
        # pandas and create false source-run errors.
        return compat_frame(output.tail(int(count))[requested].reset_index(drop=True))

    def bbi_frozen(
        security_list: Any,
        check_date: Any = None,
        timeperiod1: int = 3,
        timeperiod2: int = 6,
        timeperiod3: int = 12,
        timeperiod4: int = 24,
        unit: str = "1d",
        include_now: bool = True,
        **kwargs: Any,
    ) -> dict[str, float]:
        del kwargs
        names = [security_list] if isinstance(security_list, str) else list(security_list)
        cutoff = pd.Timestamp(check_date) if check_date is not None else None
        periods = [int(timeperiod1), int(timeperiod2), int(timeperiod3), int(timeperiod4)]
        result: dict[str, float] = {}
        for name in names:
            bars = get_bars_frozen(
                str(name),
                max(periods),
                unit=unit,
                fields=["close"],
                include_now=include_now,
                end_dt=cutoff,
            )
            if len(bars) < max(periods):
                result[str(name)] = float("nan")
                continue
            means = [float(bars["close"].tail(period).mean()) for period in periods]
            result[str(name)] = float(sum(means) / len(means))
        return result

    class FrozenCurrentDataEntry:
        def __init__(self, security: str):
            self.security = security

        @property
        def last_price(self) -> float:
            feed = current_feed(self.security)
            return float(feed.close[0]) if feed is not None else float("nan")

        @property
        def day_open(self) -> float:
            feed = current_feed(self.security)
            value = float(feed.open[0]) if feed is not None else float("nan")
            if len(shim_debug) < 8:
                shim_debug.append(
                    {
                        "api": "current_data.day_open",
                        "security": self.security,
                        "value": value,
                        "feed_found": feed is not None,
                    }
                )
            return value

        @property
        def name(self) -> str:
            return self.security

        @property
        def paused(self) -> bool:
            return False

        @property
        def is_st(self) -> bool:
            return False

    class FrozenCurrentData:
        def __getitem__(self, security: str) -> FrozenCurrentDataEntry:
            return FrozenCurrentDataEntry(security)

    def current_data_proxy(strategy: Any = None) -> FrozenCurrentData:
        del strategy
        return FrozenCurrentData()

    def line_frame(security: str, count: int, fields: list[str], ago: int = 1) -> pd.DataFrame:
        data = current_feed(security)
        strategy = wrapper_get_current_strategy()
        size = 0 if data is None else min(int(count), max(0, len(data) - ago))
        if data is None or size == 0:
            source_key = resolve_input_key(security)
            cutoff = (
                pd.Timestamp(strategy.current_dt)
                if strategy is not None and strategy.current_dt is not None
                else pd.Timestamp(args.start)
            )
            if source_key is not None:
                fallback = frames[source_key].loc[lambda frame: frame.index < cutoff].tail(
                    int(count)
                )
                if not fallback.empty:
                    result = fallback.copy()
                    result.index = pd.to_datetime(result.index)
                    return pd.DataFrame(
                        {
                            field: (
                                result[field]
                                if field in result
                                else [float("nan")] * len(result)
                            )
                            for field in fields
                        },
                        index=result.index,
                    )
            empty_history_requests.append(
                {
                    "as_of": (
                        strategy.current_dt.date().isoformat()
                        if strategy is not None and strategy.current_dt is not None
                        else None
                    ),
                    "security": security,
                    "count": int(count),
                    "available_bars": None if data is None else int(len(data)),
                    "reason": "feed_not_found" if data is None else "no_history",
                }
            )
            return pd.DataFrame(columns=fields)
        index = pd.to_datetime(list(data.datetime.get(size=size, ago=ago)))
        values: dict[str, list[Any]] = {}
        for field in fields:
            line = getattr(data, field, None)
            values[field] = (
                list(line.get(size=size, ago=ago))
                if line is not None
                else [float("nan")] * size
            )
        return pd.DataFrame(values, index=index)

    def attribute_history(
        security: str,
        count: int,
        unit: str = "1d",
        fields: list[str] | None = None,
        skip_paused: bool = True,
        df: bool = True,
        fq: str = "pre",
        cache_dir: str = "stock_cache",
        end_date: str | None = None,
    ) -> pd.DataFrame | dict[str, list[Any]]:
        del skip_paused, fq, cache_dir
        requested = fields or ["open", "close", "high", "low", "volume", "money"]
        source_fields = list(dict.fromkeys([*requested, "close", "volume", "amount"]))
        # Daily history must be aligned to the same prior session across all
        # securities.  Backtrader feeds can have different previous-bar dates
        # around IPO/listing gaps; using each feed's ``ago=1`` independently
        # would make JoinQuant-style ``history(...).T`` gain multiple columns.
        # The frozen frame is the authoritative date-aligned source.
        cutoff = _clamped_cutoff(end_date)
        source_key = resolve_input_key(security)
        daily_unit = str(unit).lower() in {"1d", "daily", "d"}
        if source_key is not None and daily_unit:
            static = _daily_frame(source_key, cutoff, include_now=False).tail(int(count))
            result = compat_frame(pd.DataFrame(
                {
                    field: (
                        static[field]
                        if field in static
                        else [float("nan")] * len(static)
                    )
                    for field in source_fields
                },
                index=static.index,
            ).reset_index(drop=True))
        else:
            result = get_bars_frozen(
                security,
                count,
                unit=unit,
                fields=source_fields,
                include_now=False,
                end_dt=cutoff,
            )
        # JoinQuant's factor line is a corporate-action adjustment factor.
        # The Tencent qfq source input is already adjusted; absent an explicit
        # factor table, the only auditable compatibility value is 1.0.
        if "factor" in requested and (
            "factor" not in result or result["factor"].isna().all()
        ):
            result["factor"] = 1.0
        if "money" in requested and "close" in result and "volume" in result:
            if "amount" in result:
                result["money"] = result["amount"]
            else:
                result["money"] = result["close"] * result["volume"]
        result = result[requested]
        return result if df else {column: result[column].tolist() for column in result}

    def history(
        count: int,
        unit: str = "1d",
        field: str = "close",
        security_list: str | list[str] | None = None,
        df: bool = True,
        skip_paused: bool = False,
        fq: str = "pre",
        cache_dir: str = "stock_cache",
        end_date: str | None = None,
    ) -> pd.DataFrame | dict[str, list[Any]]:
        del skip_paused, fq, cache_dir
        symbols = [security_list] if isinstance(security_list, str) else (security_list or [])
        daily_unit = str(unit).lower() in {"1d", "daily", "d"}
        if daily_unit:
            cutoff = _clamped_cutoff(end_date)
            series_by_symbol: dict[str, pd.Series] = {}
            for symbol in symbols:
                source_key = resolve_input_key(str(symbol))
                if source_key is None:
                    series_by_symbol[str(symbol)] = pd.Series(dtype=float)
                    continue
                static = _daily_frame(source_key, cutoff, include_now=False).tail(int(count))
                if field == "money":
                    series = (
                        static["amount"]
                        if "amount" in static
                        else static["close"] * static["volume"]
                    )
                elif field in static:
                    series = static[field]
                else:
                    series = pd.Series(float("nan"), index=static.index)
                series_by_symbol[str(symbol)] = series
            result = compat_frame(pd.DataFrame(series_by_symbol))
            if len(shim_debug) < 8:
                shim_debug.append(
                    {
                        "api": "history",
                        "field": field,
                        "symbols": [str(symbol) for symbol in symbols[:20]],
                        "shape": list(result.shape),
                        "non_null": int(result.notna().sum().sum()),
                    }
                )
        else:
            result = compat_frame(
                pd.DataFrame(
                    {
                        symbol: attribute_history(
                            symbol, count, unit=unit, fields=[field], end_date=end_date
                        )[field]
                        for symbol in symbols
                    }
                )
            )
        # JoinQuant returns one aligned observation for ``count=1`` even when
        # a cross-border ETF's last local bar is one session older.  Reindex
        # to the latest available prior session and leave missing symbols as
        # NaN instead of allowing pandas to create a two-column transpose.
        if str(unit).lower() in {"1d", "daily", "d"} and int(count) == 1 and not result.empty:
            result = result.reindex([result.index.max()])
        if daily_unit:
            result = compat_frame(result.reset_index(drop=True))
        return result if df else {column: result[column].tolist() for column in result}

    def get_price(
        symbols: str | list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        frequency: str = "daily",
        fields: list[str] | None = None,
        count: int | None = None,
        panel: bool = True,
        **kwargs: Any,
    ) -> Any:
        del kwargs
        requested = fields or ["open", "high", "low", "close", "volume"]
        unit = "1d" if str(frequency).lower() in {"daily", "1d", "d"} else str(frequency)
        scalar_request = isinstance(symbols, str)
        if scalar_request:
            assert isinstance(symbols, str)
            names = [symbols]
        else:
            assert not isinstance(symbols, str)
            names = list(symbols)
        outputs: dict[str, pd.DataFrame] = {}
        for symbol in names:
            source_key = resolve_input_key(symbol)
            if source_key is None:
                result = pd.DataFrame(columns=requested)
            else:
                cutoff = _clamped_cutoff(end_date)
                result = (
                    _daily_frame(source_key, cutoff, include_now=True)
                    if _frequency_minutes(unit) is None
                    else _intraday_frame(source_key, cutoff, unit, include_now=True)
                )
                result = result.tail(int(count or 10**9))
                for field in requested:
                    if field not in result:
                        result[field] = float("nan")
                result = result[requested]
            if start_date is not None:
                result = result.loc[result.index >= pd.Timestamp(start_date)]
            if end_date is not None:
                result = result.loc[result.index <= pd.Timestamp(end_date)]
            outputs[symbol] = result.reset_index(names="datetime")
        if scalar_request:
            return outputs[names[0]]
        if panel:
            return {
                field: pd.DataFrame(
                    {symbol: data.set_index("datetime")[field] for symbol, data in outputs.items()}
                ).sort_index()
                for field in requested
            }
        return pd.concat(
            [data.assign(code=symbol) for symbol, data in outputs.items()], ignore_index=True
        )

    def load_data(symbol: str, start: str, end: str, **kwargs: Any):
        del kwargs
        bare = symbol.split(".", maxsplit=1)[0]
        resolved = symbol if symbol in frames else next(
            (key for key in frames if key.split(".", maxsplit=1)[0] == bare), None
        )
        if resolved is None:
            raise ValueError(f"frozen source input has no security: {symbol}")
        data = frames[resolved].loc[
            (frames[resolved].index >= pd.Timestamp(start))
            & (frames[resolved].index <= pd.Timestamp(end))
        ]
        if data.empty:
            raise ValueError(f"empty source data for {symbol}")
        return bt.feeds.PandasData(dataname=data.copy(), name=resolved)

    def load_minute_data(symbol: str, start: str, end: str, frequency: str = "5m"):
        resolved = resolve_input_key(symbol)
        if resolved is None:
            raise ValueError(f"frozen source input has no security: {symbol}")
        data = _intraday_frame(
            resolved,
            pd.Timestamp(end) + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1),
            frequency,
            include_now=True,
        )
        data = data.loc[
            (data.index >= pd.Timestamp(start))
            & (data.index <= pd.Timestamp(end) + pd.Timedelta(days=1))
        ]
        if data.empty:
            raise ValueError(f"empty frozen intraday source data for {symbol}")
        return bt.feeds.PandasData(dataname=data.copy(), name=resolved)

    # The source strategies call these metadata APIs during strategy
    # initialization.  Resolve them entirely from the frozen input so a
    # source-equivalence run cannot accidentally query a live cache/network.
    def source_code_aliases(security: str) -> list[str]:
        bare = security.split(".", maxsplit=1)[0]
        exchange = security.split(".", maxsplit=1)[1] if "." in security else ""
        aliases = [security, bare]
        aliases.extend(
            [
                f"{bare}.XSHG",
                f"{bare}.XSHE",
                f"{bare}.SH",
                f"{bare}.SZ",
            ]
        )
        if exchange == "XSHG":
            aliases.append(f"{bare}.SH")
        if exchange == "XSHE":
            aliases.append(f"{bare}.SZ")
        return list(dict.fromkeys(aliases))

    def normalize_frozen_code(security: str) -> str | None:
        aliases = source_code_aliases(security)
        return next(
            (
                key
                for key in frames
                if key in aliases or key.split(".", maxsplit=1)[0] == security.split(".", 1)[0]
            ),
            None,
        )

    def get_all_securities_frozen(
        types: Any = None, date: Any = None, **kwargs: Any
    ) -> pd.DataFrame:
        del kwargs
        requested = [types] if isinstance(types, str) else list(types or ["etf"])
        if not any(kind in {"etf", "fund", "stock", "index"} for kind in requested):
            return pd.DataFrame()
        rows: list[dict[str, Any]] = []
        as_of = pd.Timestamp(date) if date is not None else None
        for code, frame in frames.items():
            bare = code.split(".", maxsplit=1)[0]
            is_index = bare.startswith(("000", "399"))
            if "etf" in requested or "fund" in requested:
                if is_index:
                    continue
            elif "index" in requested and not is_index:
                continue
            if as_of is not None and frame.index.min() > as_of:
                continue
            if code.split(".", 1)[-1] in {"SH", "SZ"}:
                source_code = code.replace(".SH", ".XSHG").replace(".SZ", ".XSHE")
            else:
                source_code = code
            rows.append(
                {
                    "code": source_code,
                    "display_name": source_code,
                    "start_date": frame.index.min().date(),
                    "end_date": frame.index.max().date(),
                }
            )
        return pd.DataFrame(rows).set_index("code") if rows else pd.DataFrame()

    def get_extras_frozen(
        field: str,
        securities: Any,
        start_date: Any = None,
        end_date: Any = None,
        count: int | None = None,
        df: bool = True,
        **kwargs: Any,
    ) -> pd.DataFrame:
        del start_date, count, kwargs
        names = [securities] if isinstance(securities, str) else list(securities)
        if field != "unit_net_value":
            if field in {"is_st", "is_paused"}:
                return pd.DataFrame(
                    {name: [False] for name in names},
                    index=[
                        pd.Timestamp(end_date)
                        if end_date is not None
                        else pd.Timestamp(args.start)
                    ],
                )
            raise NotImplementedError(f"frozen source input does not provide extras field: {field}")
        as_of = pd.Timestamp(end_date) if end_date is not None else pd.Timestamp(args.start)
        values: dict[str, list[float]] = {}
        for name in names:
            key = normalize_frozen_code(str(name))
            if key is None or "unit_net_value" not in frames[key]:
                values[str(name)] = [float("nan")]
                continue
            rows = frames[key].loc[frames[key].index <= as_of, "unit_net_value"].dropna()
            values[str(name)] = [float(rows.iloc[-1])] if not rows.empty else [float("nan")]
        result = pd.DataFrame(values, index=[as_of])
        if len(shim_debug) < 8:
            shim_debug.append(
                {
                    "api": "get_extras",
                    "field": field,
                    "as_of": str(as_of.date()),
                    "security_count": len(names),
                    "non_null": int(result.notna().sum().sum()),
                }
            )
        return result if df else {column: result[column].tolist() for column in result}

    def get_security_info_frozen(security: str, **kwargs: Any) -> Any:
        del kwargs
        return SimpleNamespace(code=security, display_name=security)

    runner.get_akshare_stock_data = load_data
    runner.get_akshare_etf_data = load_data
    runner._load_minute_data = load_minute_data
    runner.get_current_data = current_data_proxy
    runner.get_current_data_wrapper = current_data_proxy
    runner.get_trades = lambda: {}
    runner.attribute_history = attribute_history
    runner.history = history
    runner.get_price = get_price
    runner.get_all_securities_jq = get_all_securities_frozen
    runner.get_all_securities = get_all_securities_frozen
    runner.get_extras = get_extras_frozen
    runner.get_extras_jq = get_extras_frozen
    runner.get_security_info_jq = get_security_info_frozen
    runner.get_bars = get_bars_frozen
    runner.get_bars_jq = get_bars_frozen
    runner.BBI = bbi_frozen

    captures: list[dict[str, Any]] = []

    def capture_call(function_name: str, original: Any):
        def wrapper(security: str, value: float, *call_args: Any, **call_kwargs: Any):
            strategy = wrapper_get_current_strategy()
            numeric_value = float(value)
            target_value = numeric_value
            if function_name == "order_target":
                feed = current_feed(security)
                price = float(feed.open[0]) if feed is not None else float("nan")
                target_value = numeric_value * price
            captures.append(
                {
                    "as_of": (
                        strategy.current_dt.date().isoformat()
                        if strategy and strategy.current_dt
                        else None
                    ),
                    "security": security,
                    "target_value": target_value,
                    "requested_value": numeric_value,
                    "call": function_name,
                }
            )
            # The source runner has a Backtrader Order whose ``__ne__``
            # implementation is not compatible with ``order != None`` used
            # by several JoinQuant scripts.  Let the real order be submitted,
            # but expose a None-compatible return to the source code; the
            # immutable capture above is the evidence object.
            original(security, value, *call_args, **call_kwargs)
            return None

        return wrapper

    for name in ("order_target_value", "order_value", "order_target"):
        setattr(runner, name, capture_call(name, getattr(runner, name)))

    run_log = args.output.with_suffix(".run.log")
    execution_error: str | None = preflight_error
    result: dict[str, Any] | None = None
    previous_alarm = signal.getsignal(signal.SIGALRM)

    def timeout_handler(signum: int, frame: Any) -> None:
        del signum, frame
        raise TimeoutError(f"source extraction exceeded {args.timeout_seconds}s")

    signal.signal(signal.SIGALRM, timeout_handler)
    signal.setitimer(signal.ITIMER_REAL, float(args.timeout_seconds))
    with (
        run_log.open("w", encoding="utf-8") as stream,
        contextlib.redirect_stdout(stream),
        contextlib.redirect_stderr(stream),
    ):
        try:
            if execution_error is None:
                try:
                    result = runner.run_jq_strategy(
                        str(args.strategy_file),
                        start_date=args.start,
                        end_date=args.end,
                        initial_capital=args.initial_capital,
                        stock_pool=codes,
                        auto_discover_stocks=False,
                        enable_resource_pack=False,
                        frequency=args.frequency,
                    )
                except Exception as exc:  # evidence utility: persist failure, then fail closed
                    execution_error = f"{type(exc).__name__}: {exc}"
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_alarm)
    log_text = run_log.read_text(encoding="utf-8")
    error_lines = [
        line.strip()
        for line in log_text.splitlines()
        if "定时器执行错误" in line or "Traceback" in line or "ModuleNotFoundError" in line
    ]
    if execution_error:
        error_lines.append(execution_error)
    execution_status = "BLOCK" if error_lines else ("NO_SIGNAL" if not captures else "PASS")
    strategy = result["strategy"] if result else None
    payload = {
        "schema_version": "jk2bt_source_signal_export/1.0",
        "strategy_id": args.strategy_id,
        "source_path": str(args.strategy_file),
        "source_sha256": _sha256(args.strategy_file),
        "source_input_path": str(args.input),
        "source_input_sha256": _sha256(args.input),
        "source_root": str(source_root),
        "source_git_revision": _git_revision(source_root),
        "source_runner_worktree_dirty": _git_worktree_dirty(source_root),
        "source_runner_sha256": _sha256(source_root / "jk2bt/core/runner.py"),
        "source_strategy_base_sha256": _sha256(source_root / "jk2bt/core/strategy_base.py"),
        "start": args.start,
        "end": args.end,
        "input_frequency": input_frequency,
        "declared_source_frequency": required_frequency,
        "runner_frequency": args.frequency,
        "intraday_code_count": len(intraday_codes),
        "missing_intraday_codes": missing_intraday,
        "missing_input_codes": missing,
        "data_provider": args.data_provider,
        "data_version": args.data_version,
        "timeout_seconds": args.timeout_seconds,
        "python_hash_seed": os.environ.get("PYTHONHASHSEED"),
        "compatibility_shim": (
            "wrapper_current_strategy_bridge_v1+"
            "attribute_history_excludes_current_v1+"
            "frozen_parquet_loader_v3+"
            "aligned_daily_history_v1+"
            "frozen_nav_extras_v1+"
            "order_target_capture_v1+"
            "source_frequency_preflight_v1+"
            "frozen_minute_loader_v1+"
            "frozen_get_bars_bbi_v1+"
            "joinquant_positional_series_v1"
        ),
        "human_review_required": True,
        "execution_status": execution_status,
        "execution_error": execution_error,
        "error_line_count": len(error_lines),
        "error_lines_sample": error_lines[:20],
        "empty_history_request_count": len(empty_history_requests),
        "empty_history_requests_sample": empty_history_requests[:20],
        "compatibility_debug_sample": shim_debug[:8],
        "captures": captures,
        "nav_len": len(strategy.navs) if strategy is not None else None,
        "pnl_pct": result.get("pnl_pct") if result else None,
        "run_log": str(run_log),
    }
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--strategy-file", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--strategy-id", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument(
        "--frequency",
        default="daily",
        help="source runner bar frequency; must match an active g.unit declaration",
    )
    parser.add_argument("--initial-capital", type=float, default=1_000_000.0)
    parser.add_argument("--codes", nargs="+", default=None)
    parser.add_argument("--data-provider", default="tencent_fqkline")
    parser.add_argument("--data-version", default="qfq-day-technical-v1")
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=600.0,
        help="fail closed after this many seconds; no timeout means no durable result",
    )
    args = parser.parse_args()
    payload = _run(args)
    status = str(payload["execution_status"])
    print(
        json.dumps(
            {
                "output": str(args.output),
                "capture_count": len(payload["captures"]),
                "status": status,
            },
            ensure_ascii=False,
        )
    )
    return 0 if status == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
