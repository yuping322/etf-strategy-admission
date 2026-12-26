"""Stage 1: market data alignment and fail-loud optional dataset loading."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from ...core.parsing import normalize_trade_date
from ...data.contracts import ETFDataProvider, validate_price_panel
from ...runner import _parse_known_at_utc, synthesize_missing_corporate_actions_from_adj_factor

OPTIONAL_DATASET_NAMES: tuple[str, ...] = (
    "etf_nav_iopv",
    "etf_benchmark_daily",
    "etf_market_intraday",
    "index_market_daily",
    "regime_daily",
    "macro_bond_yield",
    "index_valuation",
    "macro_fx_usdcny",
    "etf_share_flow",
    "etf_nav_premium",
    "etf_option_iv_surface",
    "industry_membership",
    "cross_border_calendar",
)


@dataclass(frozen=True)
class AlignedMarketData:
    """Validated and indexed market datasets ready for day-by-day backtest simulation."""

    instruments: pd.DataFrame
    prices: pd.DataFrame
    start_str: str
    end_str: str
    resolved_basis: str
    corporate_actions: pd.DataFrame | None
    optional_frames: dict[str, pd.DataFrame]
    trade_dates: list[pd.Timestamp]
    calendar: pd.DatetimeIndex
    price_dates_arr: Any
    day_bars_map: dict[pd.Timestamp, pd.DataFrame]
    optional_indexed: dict[str, tuple[pd.DataFrame, Any]]


def _safe_dataset(
    provider: ETFDataProvider, name: str, start: str, end: str
) -> pd.DataFrame | None:
    """Load an optional dataset, returning None only when absent.

    Corrupt parquet, Arrow, schema, or unexpected I/O errors are raised explicitly (F-14)
    instead of being silently swallowed as missing data.
    """
    dataset_fn = getattr(provider, "dataset", None)
    if not callable(dataset_fn):
        return None
    try:
        frame = dataset_fn(name, start, end)
    except (FileNotFoundError, KeyError):
        return None
    if isinstance(frame, pd.DataFrame) and not frame.empty:
        return frame.copy()
    return None


_load_optional_dataset = _safe_dataset


def _normalize_instrument_dates(instruments: pd.DataFrame) -> pd.DataFrame:
    normalized = instruments.copy()
    for dcol in ("listing_date", "delisting_date", "effective_from", "effective_to"):
        if dcol in normalized.columns and normalized[dcol].notna().any():
            normalized[dcol] = pd.to_datetime(normalized[dcol], errors="coerce")
    return normalized


def _index_optional_frames(
    optional_frames: dict[str, pd.DataFrame],
) -> dict[str, tuple[pd.DataFrame, Any]]:
    optional_indexed: dict[str, tuple[pd.DataFrame, Any]] = {}
    for name, frame in optional_frames.items():
        sorted_opt = frame.copy()
        if "known_at" in sorted_opt.columns:
            parsed_ok = _parse_known_at_utc(sorted_opt["known_at"])
            if not parsed_ok.isna().any():
                sorted_opt["known_at"] = parsed_ok
        if "trade_date" in sorted_opt.columns:
            sorted_opt["trade_date"] = normalize_trade_date(sorted_opt["trade_date"])
            sorted_opt = sorted_opt.sort_values("trade_date").reset_index(drop=True)
            optional_indexed[name] = (sorted_opt, sorted_opt["trade_date"].to_numpy())
        else:
            optional_indexed[name] = (sorted_opt, None)
    return optional_indexed


def align_market_data(
    *,
    provider: ETFDataProvider,
    start_date: str | None = None,
    end_date: str | None = None,
    price_basis: str | None = None,
) -> AlignedMarketData:
    """Load, validate, date-filter, and index all market panels for a backtest run."""
    instruments = _normalize_instrument_dates(provider.instrument_master())
    prices = provider.prices(start_date or "2000-01-01", end_date or "2099-12-31").copy()
    validate_price_panel(prices)
    prices["trade_date"] = normalize_trade_date(prices["trade_date"])
    if start_date:
        prices = prices.loc[prices["trade_date"].ge(pd.Timestamp(start_date))]
    if end_date:
        prices = prices.loc[prices["trade_date"].le(pd.Timestamp(end_date))]
    if prices.empty:
        raise ValueError("portfolio backtest price panel is empty for requested window")

    start_str = str(prices["trade_date"].min().date())
    end_str = str(prices["trade_date"].max().date())
    resolved_basis = price_basis or str(
        getattr(provider, "price_basis", "qfq_legacy") or "qfq_legacy"
    )
    corporate_actions = (
        synthesize_missing_corporate_actions_from_adj_factor(
            prices,
            _safe_dataset(provider, "corporate_actions", start_str, end_str),
            price_basis=resolved_basis,
        )
        if resolved_basis == "raw_with_adj_factor"
        else None
    )

    optional_frames: dict[str, pd.DataFrame] = {}
    for ds_name in OPTIONAL_DATASET_NAMES:
        loaded = _safe_dataset(provider, ds_name, start_str, end_str)
        if loaded is not None:
            optional_frames[ds_name] = loaded

    trade_dates = sorted(pd.Timestamp(d) for d in prices["trade_date"].unique())
    calendar = pd.DatetimeIndex(trade_dates)

    prices = prices.sort_values(["trade_date", "security_code"]).reset_index(drop=True)
    if "known_at" in prices.columns:
        parsed_k = _parse_known_at_utc(prices["known_at"])
        if not parsed_k.isna().any():
            prices["known_at"] = parsed_k
    price_dates_arr = prices["trade_date"].to_numpy()
    day_bars_map: dict[pd.Timestamp, pd.DataFrame] = {
        pd.Timestamp(d): grp for d, grp in prices.groupby("trade_date", sort=False)
    }
    optional_indexed = _index_optional_frames(optional_frames)

    return AlignedMarketData(
        instruments=instruments,
        prices=prices,
        start_str=start_str,
        end_str=end_str,
        resolved_basis=resolved_basis,
        corporate_actions=corporate_actions,
        optional_frames=optional_frames,
        trade_dates=trade_dates,
        calendar=calendar,
        price_dates_arr=price_dates_arr,
        day_bars_map=day_bars_map,
        optional_indexed=optional_indexed,
    )


def compute_decision_timestamps(
    dt: pd.Timestamp,
    next_dt: pd.Timestamp,
    day_bars: pd.DataFrame,
) -> tuple[pd.Timestamp, pd.Timestamp, pd.Timestamp]:
    """Compute Shanghai-localized (effective_from_ts, cutoff_ts, cutoff_utc) for a signal date."""
    effective_from_ts = (
        next_dt.tz_localize("Asia/Shanghai") + pd.Timedelta(hours=9, minutes=30)
        if next_dt.tzinfo is None
        else next_dt.tz_convert("Asia/Shanghai").replace(
            hour=9, minute=30, second=0, microsecond=0
        )
    )
    cutoff_ts = (
        dt.tz_localize("Asia/Shanghai") + pd.Timedelta(hours=16)
        if dt.tzinfo is None
        else dt.tz_convert("Asia/Shanghai").replace(hour=16, minute=0, second=0, microsecond=0)
    )
    if "known_at" in day_bars.columns and not day_bars.empty:
        obs_known = _parse_known_at_utc(day_bars["known_at"]).dropna()
        if not obs_known.empty:
            cutoff_ts = pd.Timestamp(obs_known.max()).tz_convert("Asia/Shanghai")
    if cutoff_ts >= effective_from_ts:
        cutoff_ts = effective_from_ts - pd.Timedelta(seconds=1)
    return effective_from_ts, cutoff_ts, cutoff_ts.tz_convert("UTC")


def _filter_known_at(frame: pd.DataFrame, cutoff_utc: pd.Timestamp) -> pd.DataFrame:
    if "known_at" in frame.columns and not frame.empty:
        known_utc = _parse_known_at_utc(frame["known_at"])
        return frame.loc[known_utc.le(cutoff_utc)]
    return frame


def build_point_in_time_frames(
    market: AlignedMarketData,
    dt: pd.Timestamp,
    cutoff_utc: pd.Timestamp,
) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
    """Slice market prices and optional datasets strictly up to (dt, cutoff_utc)."""
    p_cut = int(market.price_dates_arr.searchsorted(dt.to_datetime64(), side="right"))
    bounded_prices = _filter_known_at(market.prices.iloc[:p_cut], cutoff_utc)
    bounded_frames: dict[str, pd.DataFrame] = {"etf_market_daily": bounded_prices}

    for name, (opt_df, opt_arr) in market.optional_indexed.items():
        if opt_arr is not None:
            o_cut = int(opt_arr.searchsorted(dt.to_datetime64(), side="right"))
            cur_opt = opt_df.iloc[:o_cut]
        elif "ex_date" in opt_df.columns:
            ex_dt = normalize_trade_date(opt_df["ex_date"])
            cur_opt = opt_df.loc[ex_dt.le(dt)]
        elif "effective_from" in opt_df.columns:
            eff_dt = pd.to_datetime(opt_df["effective_from"], errors="coerce")
            cur_opt = opt_df.loc[eff_dt.le(dt)]
        else:
            cur_opt = opt_df
        bounded_frames[name] = _filter_known_at(cur_opt, cutoff_utc)

    return bounded_prices, bounded_frames
