"""L1 compatibility facade re-exporting L0 passport schema."""

from __future__ import annotations

from ..dependency.passport import ETF_PASSPORT_SCHEMA, ETFStrategyPassport

__all__ = ["ETF_PASSPORT_SCHEMA", "ETFStrategyPassport"]
