"""Data provider contracts and market panel conventions."""

from __future__ import annotations

from typing import Protocol

import pandas as pd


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
        cross_border = frame["cross_border"].map(_coerce_bool)
        if not cross_border.eq(frame["product_type"].eq("cross_border")).all():
            raise ValueError("instrument master/2.0 cross_border disagrees with product_type")
        statuses = {"required", "not_applicable"}
        if not frame["tracking_index_status"].astype(str).isin(statuses).all():
            raise ValueError("instrument master/2.0 contains invalid tracking_index_status")
    if frame["security_code"].duplicated().any():
        raise ValueError("instrument master has duplicate security_code")
    if not frame["asset_type"].eq("etf").all():
        raise ValueError("first implementation only supports asset_type=etf")
    if pd.to_datetime(frame["listing_date"], errors="coerce").isna().any():
        raise ValueError("instrument master contains invalid listing_date")
    if "delisting_date" in frame:
        delisting = pd.to_datetime(frame["delisting_date"], errors="coerce")
        listing = pd.to_datetime(frame["listing_date"], errors="coerce")
        invalid = delisting.notna() & (delisting < listing)
        if invalid.any():
            raise ValueError("instrument master contains delisting_date before listing_date")


def validate_price_panel(frame: pd.DataFrame) -> None:
    missing = sorted(REQUIRED_PRICE_COLUMNS - set(frame.columns))
    if missing:
        raise ValueError(f"price panel missing columns: {missing}")
    if frame.duplicated(["trade_date", "security_code"]).any():
        raise ValueError("price panel has duplicate date/security rows")
    if frame["trade_date"].isna().any() or frame["security_code"].isna().any():
        raise ValueError("price panel contains null date/security keys")
    for column in ("open", "close", "amount"):
        values = pd.to_numeric(frame[column], errors="coerce")
        if values.isna().any() or (values < 0).any():
            raise ValueError(f"price panel contains invalid {column}")
    if "adj_factor" in frame.columns:
        adj = pd.to_numeric(frame["adj_factor"], errors="coerce")
        finite = adj.map(lambda v: v == v and abs(v) != float("inf"))
        if adj.isna().any() or (adj <= 0).any() or (~finite).any():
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
            out["cross_border"].map(_coerce_bool)
            if "cross_border" in out
            else pd.Series(False, index=out.index)
        )
        out["product_type"] = "cross_border" if cross_border_values.any() else "domestic_equity"
        if "cross_border" in out:
            out.loc[cross_border_values, "product_type"] = "cross_border"
    if "cross_border" not in out:
        out["cross_border"] = out["product_type"].eq("cross_border")
    else:
        out["cross_border"] = out["cross_border"].map(_coerce_bool)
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
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return bool(value)


def validate_corporate_actions(frame: pd.DataFrame) -> None:
    """Validate optional corporate_actions table schema (F-08)."""
    if frame.empty:
        return
    code_col = "security_code" if "security_code" in frame.columns else "code"
    required = {code_col, "ex_date", "action_type"}
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"corporate_actions missing required columns: {missing}")
    if pd.to_datetime(frame["ex_date"], errors="coerce").isna().any():
        raise ValueError("corporate_actions contains unparseable ex_date values")
    valid_types = {"cash_dividend", "split", "reverse_split"}
    bad = sorted(set(frame["action_type"].astype(str).str.lower()) - valid_types)
    if bad:
        raise ValueError(f"corporate_actions has unsupported action_type: {bad}")
    if "cash_per_share" in frame.columns:
        vals = pd.to_numeric(frame["cash_per_share"], errors="coerce").dropna()
        if (vals < 0).any():
            raise ValueError("corporate_actions cash_per_share must be non-negative")
    if "split_ratio" in frame.columns:
        vals = pd.to_numeric(frame["split_ratio"], errors="coerce").dropna()
        if (vals <= 0).any():
            raise ValueError("corporate_actions split_ratio must be positive")
