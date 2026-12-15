"""Base protocols, universe/catalog resolution, and continuity checks (F-03 / WP1)."""

from __future__ import annotations

import hashlib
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
    elif sleeve in {"money", "cash"} or bool(meta.get("cash_equivalent", False)):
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
        code = str(raw_code).strip().upper()
        if code in entries:
            raise ValueError(f"duplicate security_code in instrument catalog: {code}")
        to_tencent_symbol(code)
        sleeve = str(meta.get("sleeve", "")).strip()
        clone_group_id = str(meta.get("clone_group_id", "")).strip()
        if not sleeve or not clone_group_id:
            raise ValueError(
                f"instrument catalog entry {code} requires sleeve and clone_group_id"
            )
        settlement_cycle = str(meta.get("settlement_cycle", "T+1")).strip().upper()
        if settlement_cycle not in {"T+0", "T+1"}:
            raise ValueError(
                f"instrument catalog entry {code} has unsupported settlement_cycle: "
                f"{settlement_cycle}"
            )
        cross_border = bool(meta.get("cross_border", False))
        product_type = _infer_product_type(meta, sleeve, cross_border)
        ti_raw = meta.get("tracking_index")
        tracking_index: TrackingIndexSpec | None = None
        if ti_raw is not None:
            if not isinstance(ti_raw, dict):
                raise ValueError(
                    f"instrument catalog entry {code} tracking_index must be a mapping or null"
                )
            ti_code = str(ti_raw.get("code", "")).strip().upper()
            ti_id = str(ti_raw.get("index_id", "")).strip()
            if not ti_code or not ti_id:
                raise ValueError(
                    f"instrument catalog entry {code} tracking_index requires code and index_id"
                )
            to_tencent_symbol(ti_code)
            idx_mkt_code_raw = ti_raw.get("index_market_code")
            tracking_index = TrackingIndexSpec(
                code=ti_code,
                index_id=ti_id,
                role=str(ti_raw.get("role", "equity_index")).strip() or "equity_index",
                include_in_index_market_daily=bool(
                    ti_raw.get("include_in_index_market_daily", False)
                ),
                index_market_code=(
                    str(idx_mkt_code_raw).strip().upper()
                    if idx_mkt_code_raw is not None and str(idx_mkt_code_raw).strip()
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
            cash_equivalent=bool(meta.get("cash_equivalent", product_type == "money")),
            tracking_index=tracking_index,
            asset_type=str(meta.get("asset_type", "etf")).strip() or "etf",
            product_type=product_type,
            currency=str(meta.get("currency", "CNY")).strip().upper() or "CNY",
            sector=str(meta.get("sector", "")).strip() or sleeve,
            underlying_market_id=(
                str(meta.get("underlying_market_id", "")).strip() or clone_group_id
            ),
            listing_date=(
                str(listing_raw).strip()
                if listing_raw is not None and str(listing_raw).strip()
                else None
            ),
            delisting_date=(
                str(delisting_raw).strip()
                if delisting_raw is not None and str(delisting_raw).strip()
                else None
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
            code = str(raw_code).strip().upper()
            if code and code not in tradable:
                tradable.append(code)
        for raw_code in entry.get("signal_only_codes") or []:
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
    so corporate splits do not trigger false positives.
    """
    if frame.empty or "close" not in frame.columns:
        return []
    ordered = frame.sort_values("trade_date") if "trade_date" in frame.columns else frame
    close_series = pd.to_numeric(ordered["close"], errors="coerce")
    if "adj_factor" in ordered.columns:
        adj_series = pd.to_numeric(ordered["adj_factor"], errors="coerce").fillna(1.0)
        close_series = close_series * adj_series
    closes = close_series.dropna().tolist()
    if not closes:
        return []
    warnings: list[str] = []
    anchor = prev_close
    for idx, close_val in enumerate(closes):
        if anchor is not None and anchor > 0:
            jump = abs(close_val / anchor - 1.0)
            if jump > max_jump_pct:
                warnings.append(
                    f"price_jump_exceeds_{int(max_jump_pct * 100)}pct:"
                    f"row={idx}:prev={anchor:.6f}:curr={close_val:.6f}:jump={jump:.4f}"
                )
        anchor = close_val
    return warnings
