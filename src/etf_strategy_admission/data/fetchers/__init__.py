"""Config-driven market data fetchers with multi-source failover (F-03)."""

from .base import (
    FetchResult,
    MarketDataFetcher,
    UniverseSymbolPlan,
    resolve_universe_symbols,
    to_eastmoney_secid,
    to_tencent_symbol,
    validate_price_continuity,
)
from .failover import (
    EastmoneyKlineFetcher,
    FailoverMarketDataFetcher,
    PurchasedExportFetcher,
    TencentFqklineFetcher,
)

__all__ = [
    "EastmoneyKlineFetcher",
    "FailoverMarketDataFetcher",
    "FetchResult",
    "MarketDataFetcher",
    "PurchasedExportFetcher",
    "TencentFqklineFetcher",
    "UniverseSymbolPlan",
    "resolve_universe_symbols",
    "to_eastmoney_secid",
    "to_tencent_symbol",
    "validate_price_continuity",
]
