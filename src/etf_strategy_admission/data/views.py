"""Point-in-time data views exposed to external strategy packages."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import pandas as pd

from ..core.parsing import normalize_trade_date
from ..primitives import normalize_shanghai_utc


@dataclass(frozen=True)
class StrategyDataView:
    """Read-only, as-of bounded inputs for one intent build.

    The runner owns the full provider frame, but a strategy only receives this
    view.  Every returned frame is a copy and is bounded before it leaves the
    core, so a strategy cannot accidentally inspect a future bar.
    """

    _price_frame: pd.DataFrame
    _instrument_frame: pd.DataFrame
    as_of: pd.Timestamp
    known_cutoff: pd.Timestamp
    _dataset_frames: Mapping[str, pd.DataFrame] | None = None
    _allowed_fields: Mapping[str, tuple[str, ...]] | None = None
    universe_id: str | None = None
    price_mode: str = "hfq"

    def __post_init__(self) -> None:
        raw_frames = dict(self._dataset_frames or {})
        if "etf_market_daily" not in raw_frames:
            raw_frames["etf_market_daily"] = self._price_frame
        if "etf_instrument_master" not in raw_frames:
            raw_frames["etf_instrument_master"] = self._instrument_frame
        as_of = normalize_trade_date(self.as_of)
        if pd.isna(as_of):
            raise ValueError("strategy data view as_of cannot be NaT")
        cutoff_ts = pd.Timestamp(self.known_cutoff)
        if pd.isna(cutoff_ts):
            raise ValueError("strategy data view known_cutoff cannot be NaT")
        cutoff_utc = normalize_shanghai_utc(cutoff_ts)
        frames: dict[str, pd.DataFrame] = {}
        for name, frame in raw_frames.items():
            if not isinstance(frame, pd.DataFrame):
                raise TypeError(f"strategy data dataset must be a DataFrame: {name}")
            current = frame.copy()
            if name == "etf_market_daily" and "trade_date" not in current.columns:
                raise ValueError("strategy data view requires trade_date")
            if "trade_date" in current.columns and not current.empty:
                current["trade_date"] = normalize_trade_date(current["trade_date"])
                if current["trade_date"].isna().any():
                    raise ValueError(
                        f"strategy data dataset contains invalid trade_date rows: {name}"
                    )
                if current["trade_date"].gt(as_of).any():
                    if name == "etf_market_daily":
                        raise ValueError("strategy data view contains future prices")
                    raise ValueError(f"strategy data dataset contains future rows: {name}")
            if "known_at" in current.columns and not current.empty:
                known_at = normalize_shanghai_utc(current["known_at"], errors="coerce")
                if known_at.isna().any():
                    raise ValueError(
                        f"strategy data dataset contains invalid/NaT known_at rows: {name}"
                    )
                if known_at.gt(cutoff_utc).any():
                    raise ValueError(f"strategy data dataset contains future known_at rows: {name}")
            if "ex_date" in current.columns and not current.empty:
                ex_dates = normalize_trade_date(current["ex_date"])
                if ex_dates.isna().any():
                    raise ValueError(
                        f"strategy data dataset contains invalid/NaT ex_date rows: {name}"
                    )
                if ex_dates.gt(as_of).any():
                    raise ValueError(f"strategy data dataset contains future ex_date rows: {name}")
            if "effective_from" in current.columns and not current.empty:
                effective_from = normalize_trade_date(current["effective_from"])
                if effective_from.isna().any():
                    raise ValueError(
                        f"strategy data dataset contains invalid/NaT effective_from rows: {name}"
                    )
            frames[name] = current
        object.__setattr__(self, "_price_frame", frames["etf_market_daily"])
        object.__setattr__(self, "_instrument_frame", frames["etf_instrument_master"])
        object.__setattr__(self, "_dataset_frames", frames)
        object.__setattr__(self, "as_of", as_of)
        object.__setattr__(self, "known_cutoff", cutoff_ts)

    def prices(self, *, price_mode: str | None = None) -> pd.DataFrame:
        frame = self.dataset("etf_market_daily")
        mode = (price_mode or self.price_mode or "hfq").strip().lower()
        if mode not in {"hfq", "raw"}:
            raise ValueError(f"unsupported price_mode: {mode}")
        if not frame.empty:
            for col in ("open", "high", "low", "close"):
                if col in frame.columns:
                    vals = pd.to_numeric(frame[col], errors="coerce").to_numpy(
                        dtype=float, na_value=float("nan")
                    )
                    if not (np.isfinite(vals).all() and (vals > 0).all()):
                        raise ValueError(f"etf_market_daily contains invalid {col}")
        if mode == "hfq" and "adj_factor" in frame.columns:
            factor = pd.to_numeric(frame["adj_factor"], errors="coerce")
            factor_arr = factor.to_numpy(dtype=float, na_value=float("nan"))
            if not (np.isfinite(factor_arr).all() and (factor_arr > 0).all()):
                raise ValueError("etf_market_daily contains invalid adj_factor")
            adjusted = frame.copy()
            if "close" in adjusted.columns and "raw_close" not in adjusted.columns:
                adjusted["raw_close"] = pd.to_numeric(adjusted["close"], errors="coerce")
            for col in ("open", "high", "low", "close"):
                if col in adjusted.columns:
                    adjusted[col] = pd.to_numeric(adjusted[col], errors="coerce") * factor
            return adjusted
        return frame

    def universe(self) -> pd.DataFrame:
        """Return only approved, as-of valid members for this strategy."""
        frame = self.instrument_master()
        if "asset_type" in frame:
            frame = frame.loc[frame["asset_type"].eq("etf")]
        if "member_role" in frame:
            frame = frame.loc[frame["member_role"].ne("signal_only")]
        return frame.reset_index(drop=True)

    def history(
        self,
        security_codes: list[str] | tuple[str, ...] | pd.Series | None = None,
        *,
        fields: list[str] | tuple[str, ...] | None = None,
        sessions: int | None = None,
        price_mode: str | None = None,
    ) -> pd.DataFrame:
        """Return bounded, deterministically sorted historical price rows."""
        frame = self.prices(price_mode=price_mode)
        if security_codes is not None:
            codes = {str(code) for code in security_codes}
            frame = frame.loc[frame["security_code"].astype(str).isin(codes)]
        columns = ["trade_date", "security_code"]
        if fields is None:
            columns.extend([column for column in frame.columns if column not in columns])
        else:
            missing = sorted(set(fields) - set(frame.columns))
            if missing:
                raise KeyError(f"price data missing fields: {missing}")
            columns.extend(fields)
        frame = frame.loc[:, list(dict.fromkeys(columns))]
        frame = frame.sort_values(["security_code", "trade_date"])
        if sessions is not None:
            if sessions < 1:
                raise ValueError("sessions must be positive")
            frame = frame.groupby("security_code", group_keys=False).tail(sessions)
        return frame.reset_index(drop=True)

    @staticmethod
    def _as_dt(series: pd.Series) -> pd.Series:
        return normalize_trade_date(series)

    @classmethod
    def _parse_optional_dt(cls, series: pd.Series, field_name: str) -> pd.Series:
        non_empty = series.notna() & series.astype(str).str.strip().ne("")
        parsed = cls._as_dt(series)
        if (non_empty & parsed.isna()).any():
            raise ValueError(f"dataset contains invalid/NaT {field_name}")
        return parsed

    def instrument_master(self) -> pd.DataFrame:
        cached = getattr(self, "_cached_instrument_master", None)
        if cached is not None:
            return cached.copy()
        frame = self.dataset("etf_instrument_master")
        if "effective_from" in frame and not frame.empty:
            effective_from = self._as_dt(frame["effective_from"])
            if effective_from.isna().any():
                raise ValueError("etf_instrument_master contains invalid/NaT effective_from")
            frame = frame.loc[effective_from.le(self.as_of)]
        if "effective_to" in frame and frame["effective_to"].notna().any():
            effective_to = self._parse_optional_dt(frame["effective_to"], "effective_to")
            frame = frame.loc[effective_to.isna() | effective_to.gt(self.as_of)]
        if "listing_date" in frame:
            listing = self._as_dt(frame["listing_date"])
            frame = frame.loc[listing.le(self.as_of)]
        if "delisting_date" in frame and frame["delisting_date"].notna().any():
            delisting = self._parse_optional_dt(frame["delisting_date"], "delisting_date")
            frame = frame.loc[delisting.isna() | delisting.gt(self.as_of)]
        membership = (
            self.dataset("universe_membership")
            if "universe_membership" in (self._dataset_frames or {})
            else None
        )
        if membership is not None and self.universe_id:
            membership = membership.loc[membership["universe_id"].eq(self.universe_id)]
            start = self._as_dt(membership["effective_from"])
            if start.isna().any():
                raise ValueError("universe_membership contains invalid/NaT effective_from")
            if "effective_to" in membership and membership["effective_to"].notna().any():
                end = self._parse_optional_dt(membership["effective_to"], "effective_to")
                mask = start.le(self.as_of) & (end.isna() | end.gt(self.as_of))
            else:
                mask = start.le(self.as_of)
            membership = membership.loc[mask]
            if "member_role" not in frame:
                role_map = dict(
                    zip(
                        membership["security_code"].astype(str),
                        membership["member_role"],
                        strict=False,
                    )
                )
                codes = frame["security_code"].astype(str)
                frame = frame.loc[codes.isin(role_map)].copy()
                frame["member_role"] = frame["security_code"].astype(str).map(role_map)
        res = frame.reset_index(drop=True)
        object.__setattr__(self, "_cached_instrument_master", res)
        return res.copy()

    def field(self, dataset: str, name: str) -> pd.Series:
        frame = self.dataset(dataset)
        if name not in frame.columns:
            raise KeyError(f"dataset {dataset} missing field {name}")
        return frame[name].copy()

    def dataset(self, name: str) -> pd.DataFrame:
        """Return one PIT-bounded dataset, restricted to declared fields."""
        frames = self._dataset_frames or {}
        if name not in frames:
            raise KeyError(f"unsupported strategy dataset: {name}")
        frame = frames[name].copy()
        allowed = (self._allowed_fields or {}).get(name)
        if allowed:
            keys = {
                column
                for column in (
                    "trade_date",
                    "security_code",
                    "listing_date",
                    "delisting_date",
                    "adj_factor",
                )
                if column in frame.columns
            }
            columns = [column for column in (*keys, *allowed) if column in frame.columns]
            frame = frame.loc[:, list(dict.fromkeys(columns))]
        return frame
