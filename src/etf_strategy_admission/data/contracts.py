"""Data provider contracts and market panel conventions."""

from __future__ import annotations

from typing import Protocol

import numpy as np
import pandas as pd

from ..core.parsing import normalize_trade_date
from ..primitives import (
    SHANGHAI_TZ,
    normalize_shanghai_utc,
    parse_strict_bool,
    parse_strict_bool_series,
)


class ETFDataProvider(Protocol):
    def instrument_master(self) -> pd.DataFrame: ...

    def prices(self, start: str, end: str) -> pd.DataFrame: ...

    def calendar(self, start: str, end: str) -> pd.DataFrame: ...

    def snapshot(self) -> dict[str, object]: ...


# Data required by admission itself. Strategy manifests may add datasets, but
# adding a strategy must not change this platform contract.
PLATFORM_CORE_DATASETS = {
    "etf_instrument_master": frozenset(
        {
            "security_code",
            "listing_date",
            "asset_type",
            "sleeve",
            "tracking_index_id",
            "clone_group_id",
        }
    ),
    "etf_market_daily": frozenset({"trade_date", "security_code", "open", "close", "amount"}),
}

PLATFORM_OPTIONAL_DATASETS = {
    "etf_nav_iopv": frozenset({"trade_date", "security_code", "nav", "iopv"}),
    "etf_benchmark_daily": frozenset({"trade_date", "benchmark_id", "benchmark_return"}),
    "etf_market_intraday": frozenset({"trade_date", "security_code", "close"}),
    "index_market_daily": frozenset({"trade_date", "security_code", "high", "low", "close"}),
    "regime_daily": frozenset({"trade_date", "regime_id"}),
    "industry_membership": frozenset({"security_code", "group_id", "effective_from"}),
    "cross_border_calendar": frozenset({"trade_date", "market_open"}),
    "macro_bond_yield": frozenset({"trade_date", "cn_10y", "us_10y"}),
    "index_valuation": frozenset({"trade_date", "pe_ttm"}),
    "macro_fx_usdcny": frozenset({"trade_date", "usdcny"}),
    "etf_share_flow": frozenset({"trade_date", "security_code", "fd_share"}),
    "etf_nav_premium": frozenset({"trade_date", "security_code", "unit_nav", "ann_date"}),
    "etf_option_iv_surface": frozenset({"trade_date", "underlying_code", "atm_iv", "pcr_oi"}),
}


REQUIRED_INSTRUMENT_COLUMNS = {
    "security_code",
    "listing_date",
    "asset_type",
    "sleeve",
    "tracking_index_id",
    "clone_group_id",
}

INSTRUMENT_MASTER_V2_COLUMNS = {
    "product_type",
    "cross_border",
    "underlying_market_id",
    "currency",
    "tracking_index_status",
}

REQUIRED_PRICE_COLUMNS = {
    "trade_date",
    "security_code",
    "open",
    "close",
    "amount",
}


def validate_instrument_master(frame: pd.DataFrame, *, version: str = "1.0") -> None:
    missing = sorted(REQUIRED_INSTRUMENT_COLUMNS - set(frame.columns))
    if missing:
        raise ValueError(f"instrument master missing columns: {missing}")
    # Accept both the compact version used by the Python API and the
    # versioned schema id used by DatasetSpec/manifest files.
    if version == "2.0" or version.endswith("/2.0"):
        missing_v2 = sorted(INSTRUMENT_MASTER_V2_COLUMNS - set(frame.columns))
        if missing_v2:
            raise ValueError(f"instrument master/2.0 missing columns: {missing_v2}")
        allowed_types = {"domestic_equity", "bond", "money", "commodity", "cross_border", "reit"}
        if not frame["product_type"].astype(str).isin(allowed_types).all():
            raise ValueError("instrument master/2.0 contains invalid product_type")
        cross_border = frame["cross_border"].map(
            lambda value: parse_strict_bool(value, field_name="cross_border")
        )
        if not cross_border.eq(frame["product_type"].eq("cross_border")).all():
            raise ValueError("instrument master/2.0 cross_border disagrees with product_type")
        statuses = {"required", "not_applicable"}
        if not frame["tracking_index_status"].astype(str).isin(statuses).all():
            raise ValueError("instrument master/2.0 contains invalid tracking_index_status")
    if frame["security_code"].duplicated().any():
        raise ValueError("instrument master has duplicate security_code")
    if not frame["asset_type"].eq("etf").all():
        raise ValueError("first implementation only supports asset_type=etf")
    if normalize_trade_date(frame["listing_date"]).isna().any():
        raise ValueError("instrument master contains invalid listing_date")
    if "delisting_date" in frame:
        raw_delist = frame["delisting_date"]
        non_empty = raw_delist.notna() & raw_delist.astype(str).str.strip().ne("")
        delisting = normalize_trade_date(raw_delist)
        if (non_empty & delisting.isna()).any():
            raise ValueError("instrument master contains invalid delisting_date")
        listing = normalize_trade_date(frame["listing_date"])
        invalid = delisting.notna() & (delisting < listing)
        if invalid.any():
            raise ValueError("instrument master contains delisting_date before listing_date")


def validate_price_panel(frame: pd.DataFrame) -> None:
    missing = sorted(REQUIRED_PRICE_COLUMNS - set(frame.columns))
    if missing:
        raise ValueError(f"price panel missing columns: {missing}")
    if frame["trade_date"].isna().any() or frame["security_code"].isna().any():
        raise ValueError("price panel contains null date/security keys")
    normalized_utc = normalize_shanghai_utc(frame["trade_date"], errors="coerce")
    if normalized_utc.isna().any():
        raise ValueError("price panel contains invalid trade_date")
    normalized_dates = (
        normalized_utc.dt.tz_convert(SHANGHAI_TZ).dt.tz_localize(None).dt.normalize()
    )
    codes = frame["security_code"].astype(str)
    if pd.DataFrame({"trade_date": normalized_dates, "security_code": codes}).duplicated().any():
        raise ValueError("price panel has duplicate date/security rows")

    price_cols: dict[str, np.ndarray] = {}
    for column in ("open", "close", "high", "low"):
        if column not in frame.columns:
            continue
        values = pd.to_numeric(frame[column], errors="coerce")
        arr = values.to_numpy(dtype=float, na_value=float("nan"))
        if not np.isfinite(arr).all() or (arr <= 0).any():
            raise ValueError(f"price panel contains invalid {column}")
        price_cols[column] = arr

    for column in ("amount", "volume"):
        if column not in frame.columns:
            continue
        values = pd.to_numeric(frame[column], errors="coerce")
        arr = values.to_numpy(dtype=float, na_value=float("nan"))
        if not np.isfinite(arr).all() or (arr < 0).any():
            raise ValueError(f"price panel contains invalid {column}")

    open_arr = price_cols["open"]
    close_arr = price_cols["close"]
    if "high" in price_cols:
        high_arr = price_cols["high"]
        if (high_arr < open_arr).any() or (high_arr < close_arr).any():
            raise ValueError("price panel contains out-of-bounds OHLC values")
    if "low" in price_cols:
        low_arr = price_cols["low"]
        if (low_arr > open_arr).any() or (low_arr > close_arr).any():
            raise ValueError("price panel contains out-of-bounds OHLC values")
    if "high" in price_cols and "low" in price_cols:
        if (price_cols["high"] < price_cols["low"]).any():
            raise ValueError("price panel contains out-of-bounds OHLC values")

    if "adj_factor" in frame.columns:
        adj = pd.to_numeric(frame["adj_factor"], errors="coerce")
        adj_arr = adj.to_numpy(dtype=float, na_value=float("nan"))
        if not np.isfinite(adj_arr).all() or (adj_arr <= 0).any():
            raise ValueError("price panel contains invalid adj_factor")


def upgrade_instrument_master(frame: pd.DataFrame) -> pd.DataFrame:
    """Materialize a v2 master from a legacy fixture without changing source data.

    Real v2 bundles should provide every field.  This adapter exists only for
    replaying immutable v1 fixtures and is deliberately explicit in the run
    manifest so it cannot masquerade as a provider-side v2 feed.
    """
    out = frame.copy()
    if "product_type" not in out:
        cross_border_values = (
            parse_strict_bool_series(out["cross_border"], default=False, field_name="cross_border")
            if "cross_border" in out
            else pd.Series(False, index=out.index, dtype=bool)
        )
        out["product_type"] = np.where(cross_border_values, "cross_border", "domestic_equity")
    if "cross_border" not in out:
        out["cross_border"] = out["product_type"].eq("cross_border")
    else:
        existing_cb = out["cross_border"]
        has_cb = existing_cb.notna()
        parsed_cb = parse_strict_bool_series(existing_cb, default=False, field_name="cross_border")
        inferred_cb = out["product_type"].eq("cross_border")
        out["cross_border"] = np.where(has_cb, parsed_cb, inferred_cb).astype(bool)
    if "underlying_market_id" not in out:
        out["underlying_market_id"] = out.get("tracking_index_id", "")
    if "currency" not in out:
        out["currency"] = "CNY"
    if "tracking_index_status" not in out:
        tracking_index = out.get("tracking_index_id", pd.Series("", index=out.index))
        out["tracking_index_status"] = tracking_index.map(
            lambda value: (
                "not_applicable" if pd.isna(value) or str(value).strip() == "" else "required"
            )
        )
    return out


def _coerce_bool(value: object) -> bool:
    return parse_strict_bool(value, field_name="cross_border")


def validate_corporate_actions(frame: pd.DataFrame) -> None:
    """Validate optional corporate_actions table schema (F-08)."""
    if frame.empty and len(frame.columns) == 0:
        return
    code_col = "security_code" if "security_code" in frame.columns else "code"
    required = {code_col, "ex_date", "action_type"}
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"corporate_actions missing required columns: {missing}")
    if frame.empty:
        return
    if frame[code_col].isna().any() or frame[code_col].astype(str).str.strip().eq("").any():
        raise ValueError(f"corporate_actions contains empty {code_col} values")
    if normalize_trade_date(frame["ex_date"]).isna().any():
        raise ValueError("corporate_actions contains unparseable ex_date values")
    valid_types = {"cash_dividend", "split", "reverse_split"}
    action_types = frame["action_type"].astype(str).str.strip().str.lower()
    bad = sorted(set(action_types) - valid_types)
    if bad:
        raise ValueError(f"corporate_actions has unsupported action_type: {bad}")

    normalized_ex_date = normalize_trade_date(frame["ex_date"])
    dup_key_df = pd.DataFrame(
        {
            "security_code": frame[code_col].astype(str).str.strip(),
            "ex_date": normalized_ex_date,
            "action_type": action_types,
        }
    )
    if dup_key_df.duplicated().any():
        raise ValueError(
            "corporate_actions contains duplicate (security_code, ex_date, action_type) keys"
        )

    has_dividend = action_types.eq("cash_dividend")
    has_split = action_types.isin({"split", "reverse_split"})

    if has_dividend.any():
        if "cash_per_share" not in frame.columns:
            raise ValueError("corporate_actions missing required column: cash_per_share")
        div_vals = pd.to_numeric(frame.loc[has_dividend, "cash_per_share"], errors="coerce")
        div_arr = div_vals.to_numpy(dtype=float, na_value=float("nan"))
        if not np.isfinite(div_arr).all() or (div_arr <= 0).any():
            raise ValueError(
                "corporate_actions cash_per_share must be finite and positive for cash_dividend"
            )

    if has_split.any():
        if "split_ratio" not in frame.columns:
            raise ValueError("corporate_actions missing required column: split_ratio")
        split_vals = pd.to_numeric(frame.loc[has_split, "split_ratio"], errors="coerce")
        split_arr = split_vals.to_numpy(dtype=float, na_value=float("nan"))
        if not np.isfinite(split_arr).all() or (split_arr <= 0).any():
            raise ValueError(
                "corporate_actions split_ratio must be finite and positive for split/reverse_split"
            )

    if "cash_per_share" in frame.columns:
        non_null_cash = frame.loc[frame["cash_per_share"].notna(), "cash_per_share"]
        if not non_null_cash.empty:
            vals = pd.to_numeric(non_null_cash, errors="coerce")
            arr = vals.to_numpy(dtype=float, na_value=float("nan"))
            if not np.isfinite(arr).all() or (arr < 0).any():
                raise ValueError("corporate_actions cash_per_share must be finite and non-negative")

    if "split_ratio" in frame.columns:
        non_null_split = frame.loc[frame["split_ratio"].notna(), "split_ratio"]
        if not non_null_split.empty:
            vals = pd.to_numeric(non_null_split, errors="coerce")
            arr = vals.to_numpy(dtype=float, na_value=float("nan"))
            if not np.isfinite(arr).all() or (arr <= 0).any():
                raise ValueError("corporate_actions split_ratio must be finite and positive")
