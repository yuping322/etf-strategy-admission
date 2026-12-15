"""Point-in-time data views exposed to external strategy packages."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import pandas as pd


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
        prices = self._price_frame.copy()
        instruments = self._instrument_frame.copy()
        if "trade_date" not in prices.columns:
            raise ValueError("strategy data view requires trade_date")
        prices["trade_date"] = pd.to_datetime(prices["trade_date"])
        as_of = pd.Timestamp(self.as_of)
        if prices["trade_date"].gt(as_of).any():
            raise ValueError("strategy data view contains future prices")
        frames = dict(self._dataset_frames or {})
        frames.setdefault("etf_market_daily", prices)
        frames.setdefault("etf_instrument_master", instruments)
        for name, frame in frames.items():
            if not isinstance(frame, pd.DataFrame):
                raise TypeError(f"strategy data dataset must be a DataFrame: {name}")
            current = frame.copy()
            if "trade_date" in current.columns:
                current["trade_date"] = pd.to_datetime(current["trade_date"])
                if current["trade_date"].gt(as_of).any():
                    raise ValueError(f"strategy data dataset contains future rows: {name}")
            if "known_at" in current.columns:
                parsed_known = pd.to_datetime(current["known_at"], errors="coerce")
                if parsed_known.isna().any():
                    parsed_known = pd.to_datetime(current["known_at"], errors="coerce", utc=True)
                if parsed_known.isna().any():
                    raise ValueError(f"strategy data dataset contains future known_at rows: {name}")
                if parsed_known.dt.tz is None:
                    known_at = parsed_known.dt.tz_localize("Asia/Shanghai").dt.tz_convert("UTC")
                else:
                    known_at = parsed_known.dt.tz_convert("UTC")
                cutoff_ts = pd.Timestamp(self.known_cutoff)
                cutoff_utc = (
                    cutoff_ts.tz_localize("Asia/Shanghai").tz_convert("UTC")
                    if cutoff_ts.tzinfo is None
                    else cutoff_ts.tz_convert("UTC")
                )
                if known_at.gt(cutoff_utc).any():
                    raise ValueError(f"strategy data dataset contains future known_at rows: {name}")
            frames[name] = current
        object.__setattr__(self, "_price_frame", frames["etf_market_daily"])
        object.__setattr__(self, "_instrument_frame", frames["etf_instrument_master"])
        object.__setattr__(self, "_dataset_frames", frames)
        object.__setattr__(self, "as_of", as_of)
        object.__setattr__(self, "known_cutoff", pd.Timestamp(self.known_cutoff))

    def prices(self, *, price_mode: str | None = None) -> pd.DataFrame:
        frame = self.dataset("etf_market_daily")
        mode = (price_mode or self.price_mode or "hfq").strip().lower()
        if mode not in {"hfq", "raw"}:
            raise ValueError(f"unsupported price_mode: {mode}")
        if mode == "hfq" and "adj_factor" in frame.columns:
            factor = pd.to_numeric(frame["adj_factor"], errors="coerce")
            finite = factor.map(lambda v: v == v and abs(v) != float("inf"))
            if factor.isna().any() or (factor <= 0).any() or (~finite).any():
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
        membership = (
            self.dataset("universe_membership")
            if "universe_membership" in (self._dataset_frames or {})
            else None
        )
        if membership is not None and self.universe_id:
            membership = membership.loc[membership["universe_id"].eq(self.universe_id)].copy()
            start = pd.to_datetime(membership["effective_from"], errors="coerce")
            end = pd.to_datetime(membership.get("effective_to"), errors="coerce")
            membership = membership.loc[start.le(self.as_of) & (end.isna() | end.gt(self.as_of))]
            membership = membership.loc[membership["member_role"].ne("signal_only")]
            if "member_role" in frame:
                frame = frame.loc[frame["member_role"].ne("signal_only")]
            else:
                frame = frame.merge(
                    membership[["security_code", "member_role"]],
                    on="security_code",
                    how="inner",
                    validate="many_to_one",
                )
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

    def instrument_master(self) -> pd.DataFrame:
        frame = self.dataset("etf_instrument_master")
        if "effective_from" in frame:
            effective_from = pd.to_datetime(frame["effective_from"], errors="coerce")
            frame = frame.loc[effective_from.isna() | effective_from.le(self.as_of)]
        if "effective_to" in frame:
            effective_to = pd.to_datetime(frame["effective_to"], errors="coerce")
            frame = frame.loc[effective_to.isna() | effective_to.gt(self.as_of)]
        if "listing_date" in frame:
            listing = pd.to_datetime(frame["listing_date"], errors="coerce")
            frame = frame.loc[listing.le(self.as_of)]
        if "delisting_date" in frame:
            delisting = pd.to_datetime(frame["delisting_date"], errors="coerce")
            frame = frame.loc[delisting.isna() | delisting.gt(self.as_of)]
        membership = (
            self.dataset("universe_membership")
            if "universe_membership" in (self._dataset_frames or {})
            else None
        )
        if membership is not None and self.universe_id:
            membership = membership.loc[membership["universe_id"].eq(self.universe_id)].copy()
            start = pd.to_datetime(membership["effective_from"], errors="coerce")
            end = pd.to_datetime(membership.get("effective_to"), errors="coerce")
            membership = membership.loc[start.le(self.as_of) & (end.isna() | end.gt(self.as_of))]
            frame = frame.merge(
                membership[["security_code", "member_role"]],
                on="security_code",
                how="inner",
                validate="many_to_one",
            )
        return frame.reset_index(drop=True)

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
