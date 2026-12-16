"""Base protocols, universe/catalog resolution, and continuity checks (F-03 / WP1)."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import pandas as pd
import yaml

AdjustMode = Literal["none", "qfq", "hfq"]
INSTRUMENT_CATALOG_SCHEMA = "instrument_catalog/1.0"
VALID_PRODUCT_TYPES = frozenset(
    {"domestic_equity", "bond", "money", "commodity", "cross_border", "reit"}
)

_TRUE_STRINGS = frozenset({"true", "1", "yes", "y", "on", "t", "是"})
_FALSE_STRINGS = frozenset({"false", "0", "no", "n", "off", "f", "否"})


def parse_strict_bool(
    value: object,
    *,
    field_name: str = "boolean",
    default: bool = False,
) -> bool:
    """Strictly parse boolean flags, rejecting truthy strings like 'false'."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"invalid boolean value for {field_name}: {value!r}")
        if value == 1:
            return True
        if value == 0:
            return False
        raise ValueError(f"invalid boolean value for {field_name}: {value!r}")
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_STRINGS:
            return True
        if normalized in _FALSE_STRINGS:
            return False
        raise ValueError(f"invalid boolean value for {field_name}: {value!r}")
    raise ValueError(f"invalid boolean value for {field_name}: {value!r}")


def _clean_optional_str(value: object, *, default: str = "") -> str:
    """Convert optional YAML scalar to stripped string without turning None into 'None'."""
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


class MarketDataFetcher(Protocol):
    source_id: str

    def fetch_daily(
        self,
        security_code: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
        adjust: AdjustMode = "qfq",
    ) -> pd.DataFrame: ...


@dataclass(frozen=True)
class FetchResult:
    security_code: str
    frame: pd.DataFrame
    source_id: str
    retries: int = 0
    failover_used: bool = False
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class UniverseSymbolPlan:
    universe_names: tuple[str, ...]
    tradable_codes: tuple[str, ...]
    signal_only_codes: tuple[str, ...]
    all_codes: tuple[str, ...]
    registry_digest: str


@dataclass(frozen=True)
class TrackingIndexSpec:
    code: str
    index_id: str
    role: str = "equity_index"
    include_in_index_market_daily: bool = False
    index_market_code: str | None = None


@dataclass(frozen=True)
class InstrumentCatalogEntry:
    security_code: str
    sleeve: str
    clone_group_id: str
    settlement_cycle: str = "T+1"
    cross_border: bool = False
    cash_equivalent: bool = False
    tracking_index: TrackingIndexSpec | None = None
    asset_type: str = "etf"
    product_type: str = "domestic_equity"
    currency: str = "CNY"
    sector: str = ""
    underlying_market_id: str = ""
    listing_date: str | None = None
    delisting_date: str | None = None

    @property
    def effective_sector(self) -> str:
        return self.sector or self.sleeve

    @property
    def effective_underlying_market_id(self) -> str:
        return self.underlying_market_id or self.clone_group_id

    @property
    def tracking_index_id(self) -> str:
        if self.tracking_index is not None:
            return self.tracking_index.index_id
        return self.clone_group_id

    @property
    def tracking_index_code(self) -> str | None:
        return self.tracking_index.code if self.tracking_index is not None else None

    @property
    def tracking_index_status(self) -> str:
        return "required" if self.tracking_index is not None else "not_applicable"


@dataclass(frozen=True)
class InstrumentCatalog:
    schema_version: str
    entries: dict[str, InstrumentCatalogEntry]
    digest: str


@dataclass(frozen=True)
class ResolvedFetchPlan:
    universe_plan: UniverseSymbolPlan
    instruments: Mapping[str, InstrumentCatalogEntry]
    tracking_indexes: Mapping[str, TrackingIndexSpec]
    signal_only_codes: tuple[str, ...]
    catalog_digest: str


def to_tencent_symbol(security_code: str) -> str:
    code, _, suffix = security_code.strip().upper().partition(".")
    if suffix in {"SH", "XSHG"}:
        return f"sh{code}"
    if suffix in {"SZ", "XSHE"}:
        return f"sz{code}"
    raise ValueError(f"unsupported exchange suffix for security_code: {security_code}")


def to_eastmoney_secid(security_code: str) -> str:
    code, _, suffix = security_code.strip().upper().partition(".")
    if suffix in {"SH", "XSHG"}:
        return f"1.{code}"
    if suffix in {"SZ", "XSHE"}:
        return f"0.{code}"
    raise ValueError(f"unsupported exchange suffix for security_code: {security_code}")


def _infer_product_type(meta: dict[str, object], sleeve: str, cross_border: bool) -> str:
    raw_pt = meta.get("product_type")
    if raw_pt is not None and str(raw_pt).strip():
        product_type = str(raw_pt).strip().lower()
    elif cross_border:
        product_type = "cross_border"
    elif sleeve == "commodity":
        product_type = "commodity"
    elif sleeve in {"bond", "fixed_income"}:
        product_type = "bond"
    elif sleeve in {"money", "cash"} or parse_strict_bool(
        meta.get("cash_equivalent"), field_name="cash_equivalent", default=False
    ):
        product_type = "money"
    else:
        product_type = "domestic_equity"
    if product_type not in VALID_PRODUCT_TYPES:
        raise ValueError(f"unsupported product_type: {product_type}")
    if cross_border != (product_type == "cross_border"):
        raise ValueError(
            f"cross_border={cross_border} conflicts with product_type={product_type}"
        )
    return product_type


def load_instrument_catalog(path: str | Path) -> InstrumentCatalog:
    catalog_path = Path(path).expanduser().resolve()
    raw_bytes = catalog_path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    raw = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != INSTRUMENT_CATALOG_SCHEMA:
        raise ValueError(f"unsupported instrument catalog schema in {catalog_path}")
    instruments_raw = raw.get("instruments")
    if not isinstance(instruments_raw, dict) or not instruments_raw:
        raise ValueError(f"instrument catalog has no instruments in {catalog_path}")

    entries: dict[str, InstrumentCatalogEntry] = {}
    for raw_code, meta in instruments_raw.items():
        if not isinstance(meta, dict):
            raise ValueError(f"instrument catalog entry must be a mapping: {raw_code}")
        code = _clean_optional_str(raw_code).upper()
        if not code:
            raise ValueError("instrument catalog entry has empty security_code")
        if code in entries:
            raise ValueError(f"duplicate security_code in instrument catalog: {code}")
        to_tencent_symbol(code)
        sleeve = _clean_optional_str(meta.get("sleeve"))
        clone_group_id = _clean_optional_str(meta.get("clone_group_id"))
        if not sleeve or not clone_group_id:
            raise ValueError(
                f"instrument catalog entry {code} requires sleeve and clone_group_id"
            )
        settlement_cycle = _clean_optional_str(
            meta.get("settlement_cycle"), default="T+1"
        ).upper()
        if settlement_cycle not in {"T+0", "T+1"}:
            raise ValueError(
                f"instrument catalog entry {code} has unsupported settlement_cycle: "
                f"{settlement_cycle}"
            )
        cross_border = parse_strict_bool(
            meta.get("cross_border"),
            field_name=f"{code}.cross_border",
            default=False,
        )
        product_type = _infer_product_type(meta, sleeve, cross_border)
        ti_raw = meta.get("tracking_index")
        tracking_index: TrackingIndexSpec | None = None
        if ti_raw is not None:
            if not isinstance(ti_raw, dict):
                raise ValueError(
                    f"instrument catalog entry {code} tracking_index must be a mapping or null"
                )
            ti_code = _clean_optional_str(ti_raw.get("code")).upper()
            ti_id = _clean_optional_str(ti_raw.get("index_id"))
            if not ti_code or not ti_id:
                raise ValueError(
                    f"instrument catalog entry {code} tracking_index requires code and index_id"
                )
            to_tencent_symbol(ti_code)
            idx_mkt_code_raw = ti_raw.get("index_market_code")
            tracking_index = TrackingIndexSpec(
                code=ti_code,
                index_id=ti_id,
                role=_clean_optional_str(ti_raw.get("role"), default="equity_index"),
                include_in_index_market_daily=parse_strict_bool(
                    ti_raw.get("include_in_index_market_daily"),
                    field_name=f"{code}.tracking_index.include_in_index_market_daily",
                    default=False,
                ),
                index_market_code=(
                    _clean_optional_str(idx_mkt_code_raw).upper() or None
                    if idx_mkt_code_raw is not None
                    else None
                ),
            )
        listing_raw = meta.get("listing_date")
        delisting_raw = meta.get("delisting_date")
        entries[code] = InstrumentCatalogEntry(
            security_code=code,
            sleeve=sleeve,
            clone_group_id=clone_group_id,
            settlement_cycle=settlement_cycle,
            cross_border=cross_border,
            cash_equivalent=parse_strict_bool(
                meta.get("cash_equivalent"),
                field_name=f"{code}.cash_equivalent",
                default=(product_type == "money"),
            ),
            tracking_index=tracking_index,
            asset_type=_clean_optional_str(meta.get("asset_type"), default="etf"),
            product_type=product_type,
            currency=_clean_optional_str(meta.get("currency"), default="CNY").upper(),
            sector=_clean_optional_str(meta.get("sector"), default=sleeve),
            underlying_market_id=_clean_optional_str(
                meta.get("underlying_market_id"), default=clone_group_id
            ),
            listing_date=(
                _clean_optional_str(listing_raw) or None if listing_raw is not None else None
            ),
            delisting_date=(
                _clean_optional_str(delisting_raw) or None if delisting_raw is not None else None
            ),
        )
    return InstrumentCatalog(
        schema_version=INSTRUMENT_CATALOG_SCHEMA,
        entries=entries,
        digest=digest,
    )


def resolve_universe_symbols(
    universe_config_path: str | Path,
    universe_names: list[str] | tuple[str, ...] | None = None,
) -> UniverseSymbolPlan:
    path = Path(universe_config_path).expanduser().resolve()
    raw_bytes = path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    raw = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != "universe_registry/1.0":
        raise ValueError(f"unsupported universe registry schema in {path}")
    universes = raw.get("universes")
    if not isinstance(universes, dict) or not universes:
        raise ValueError(f"universe registry has no universes in {path}")

    if not universe_names or list(universe_names) == ["all"]:
        selected = sorted(universes.keys())
    else:
        missing = [name for name in universe_names if name not in universes]
        if missing:
            raise ValueError(f"unknown universe names in {path}: {missing}")
        selected = list(dict.fromkeys(universe_names))

    tradable: list[str] = []
    signal_only: list[str] = []
    for name in selected:
        entry = universes[name] or {}
        for raw_code in entry.get("tradable_codes") or []:
            if raw_code is None:
                continue
            code = str(raw_code).strip().upper()
            if code and code not in tradable:
                tradable.append(code)
        for raw_code in entry.get("signal_only_codes") or []:
            if raw_code is None:
                continue
            code = str(raw_code).strip().upper()
            if code and code not in signal_only:
                signal_only.append(code)

    all_codes = list(dict.fromkeys([*tradable, *signal_only]))
    return UniverseSymbolPlan(
        universe_names=tuple(selected),
        tradable_codes=tuple(tradable),
        signal_only_codes=tuple(signal_only),
        all_codes=tuple(all_codes),
        registry_digest=digest,
    )


def resolve_catalog_entries(
    universe_config_path: str | Path,
    catalog_config_path: str | Path,
    universe_names: list[str] | tuple[str, ...] | None = None,
) -> tuple[dict[str, InstrumentCatalogEntry], UniverseSymbolPlan, InstrumentCatalog]:
    """Resolve tradable codes from universe registry against instrument catalog (fail closed)."""
    plan = resolve_universe_symbols(universe_config_path, universe_names)
    catalog = load_instrument_catalog(catalog_config_path)
    missing = sorted(code for code in plan.tradable_codes if code not in catalog.entries)
    if missing:
        raise ValueError(
            f"universe tradable codes missing from instrument catalog {catalog_config_path}: "
            f"{missing}"
        )
    resolved = {code: catalog.entries[code] for code in plan.tradable_codes}
    return resolved, plan, catalog


def resolve_fetch_plan(
    universe_config_path: str | Path,
    catalog_config_path: str | Path,
    universes: list[str] | tuple[str, ...] | None = None,
) -> ResolvedFetchPlan:
    """Resolve complete fail-closed fetch plan (instruments + tracking indexes)."""
    resolved, plan, catalog = resolve_catalog_entries(
        universe_config_path, catalog_config_path, universes
    )
    tracking_indexes = {
        code: entry.tracking_index
        for code, entry in resolved.items()
        if entry.tracking_index is not None
    }
    return ResolvedFetchPlan(
        universe_plan=plan,
        instruments=resolved,
        tracking_indexes=tracking_indexes,
        signal_only_codes=plan.signal_only_codes,
        catalog_digest=catalog.digest,
    )


def validate_price_continuity(
    prev_close: float | None,
    frame: pd.DataFrame,
    *,
    max_jump_pct: float = 0.25,
) -> list[str]:
    """Check fetched daily close series for abnormal single-day jumps.

    When ``adj_factor`` is present, continuity is evaluated on ``close * adj_factor``
    so corporate splits do not trigger false positives. Non-finite or non-positive
    ``close`` / ``adj_factor`` values emit explicit warnings and never overwrite
    the last valid anchor.
    """
    if frame.empty or "close" not in frame.columns:
        return []
    ordered = frame.sort_values("trade_date") if "trade_date" in frame.columns else frame
    close_series = pd.to_numeric(ordered["close"], errors="coerce")
    has_adj = "adj_factor" in ordered.columns
    adj_series = (
        pd.to_numeric(ordered["adj_factor"], errors="coerce") if has_adj else None
    )

    warnings: list[str] = []
    anchor: float | None = None
    if prev_close is not None:
        try:
            prev_val = float(prev_close)
        except (TypeError, ValueError):
            prev_val = float("nan")
        if not math.isfinite(prev_val) or prev_val <= 0:
            warnings.append(f"invalid_prev_close:value={prev_close}")
        else:
            anchor = prev_val

    for idx in range(len(ordered)):
        raw_close = close_series.iloc[idx]
        if pd.isna(raw_close) or not math.isfinite(float(raw_close)) or float(raw_close) <= 0:
            warnings.append(f"invalid_close:row={idx}:value={raw_close}")
            continue
        close_val = float(raw_close)
        if has_adj and adj_series is not None:
            raw_adj = adj_series.iloc[idx]
            if pd.isna(raw_adj) or not math.isfinite(float(raw_adj)) or float(raw_adj) <= 0:
                warnings.append(f"invalid_adj_factor:row={idx}:value={raw_adj}")
                continue
            effective_close = close_val * float(raw_adj)
        else:
            effective_close = close_val

        if not math.isfinite(effective_close) or effective_close <= 0:
            warnings.append(f"invalid_effective_close:row={idx}:value={effective_close}")
            continue

        if anchor is not None and anchor > 0:
            jump = abs(effective_close / anchor - 1.0)
            if jump > max_jump_pct:
                warnings.append(
                    f"price_jump_exceeds_{int(max_jump_pct * 100)}pct:"
                    f"row={idx}:prev={anchor:.6f}:curr={effective_close:.6f}:jump={jump:.4f}"
                )
        anchor = effective_close
    return warnings
