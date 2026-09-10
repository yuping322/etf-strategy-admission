"""ETF data contracts and admission-side data adapters."""

from .contracts import PLATFORM_CORE_DATASETS, PLATFORM_OPTIONAL_DATASETS
from .governance import (
    DataGovernanceSignoff,
    build_data_governance_signoff,
    persist_data_governance_signoff,
)
from .parquet_provider import ParquetETFProvider

__all__ = [
    "PLATFORM_CORE_DATASETS",
    "PLATFORM_OPTIONAL_DATASETS",
    "ParquetETFProvider",
    "DataGovernanceSignoff",
    "build_data_governance_signoff",
    "persist_data_governance_signoff",
]
