"""Immutable ETF data-bundle export helpers.

The data machine may use an approved provider (for example the locked
``analysis_v2`` wheel) to materialize only the requested date range and
logical datasets.  The evaluation machine consumes the resulting bundle and
does not need network access or the provider's local cache.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pandas as pd

from ..core.io import atomic_write_parquet as _core_atomic_write_parquet
from .bundle import write_bundle_manifest
from .contracts import (
    ETFDataProvider,
    validate_corporate_actions,
    validate_instrument_master,
    validate_price_panel,
)


def atomic_write_parquet(frame: pd.DataFrame, path: str | Path, *, index: bool = False) -> Path:
    """Atomically write a DataFrame to parquet via a same-directory temp file and os.replace."""
    return _core_atomic_write_parquet(path, frame, index=index)


_DATASET_FILES = {
    "etf_nav_iopv": "nav_iopv.parquet",
    "etf_benchmark_daily": "benchmark_returns.parquet",
    "tracking_benchmark_returns": "tracking_benchmark_returns.parquet",
    "underlying_calendar": "underlying_calendar.parquet",
    "etf_market_intraday": "etf_market_intraday.parquet",
    "index_market_daily": "index_market_daily.parquet",
    "regime_daily": "regime_daily.parquet",
    "industry_membership": "industry_membership.parquet",
    "cross_border_calendar": "cross_border_calendar.parquet",
    "corporate_actions": "corporate_actions.parquet",
}


def export_bundle(
    provider: ETFDataProvider,
    output_root: str | Path,
    *,
    start: str,
    end: str,
    datasets: Iterable[str] = (),
    benchmark_id: str | None = None,
    source_provider: str | None = None,
    source_version: str = "",
    bundle_id: str | None = None,
    exporter_release: str = "",
    exporter_sha256: str = "",
    dataset_schemas: dict[str, str] | None = None,
    adjustment_policy: str = "",
    known_at_policy: str = "",
    pit_policy: str = "",
    dataset_readiness: dict[str, Any] | None = None,
    price_basis: str = "",
) -> Path:
    """Materialize and atomically publish one immutable ETF data bundle.

    ``output_root`` must not already exist.  This prevents a later export from
    silently changing the bytes referenced by a previous run manifest.
    Optional datasets are written only when the provider exposes a loader and
    returns a non-empty frame.  A strategy that requires an omitted dataset is
    blocked later by its own Data Requirements.
    """
    destination = Path(output_root)
    if destination.exists():
        raise FileExistsError(f"immutable ETF bundle destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    requested = tuple(dict.fromkeys(str(name) for name in datasets))
    unknown = sorted(set(requested) - set(_DATASET_FILES))
    if unknown:
        raise ValueError(f"unsupported ETF bundle datasets: {unknown}")

    with tempfile.TemporaryDirectory(
        prefix=f".{destination.name}.staging-", dir=destination.parent
    ) as staging_name:
        staging = Path(staging_name)
        instruments = provider.instrument_master().copy()
        prices = provider.prices(start, end).copy()
        validate_instrument_master(instruments)
        validate_price_panel(prices)
        atomic_write_parquet(instruments, staging / "instrument_master.parquet", index=False)
        atomic_write_parquet(prices, staging / "etf_market_daily.parquet", index=False)

        loader = getattr(provider, "dataset", None)
        for logical_name in requested:
            if not callable(loader):
                raise ValueError(
                    f"requested dataset {logical_name} cannot be exported: "
                    "provider has no dataset loader"
                )
            frame = loader(logical_name, start, end)
            if not isinstance(frame, pd.DataFrame) or frame.empty:
                raise ValueError(f"requested dataset {logical_name} is unavailable or empty")
            if logical_name == "corporate_actions":
                validate_corporate_actions(frame)
            atomic_write_parquet(frame, staging / _DATASET_FILES[logical_name], index=False)

        if benchmark_id is not None:
            benchmark_loader = getattr(provider, "benchmark_returns", None)
            if not callable(benchmark_loader):
                raise ValueError("benchmark_id requested but provider has no benchmark_returns")
            benchmark = benchmark_loader(benchmark_id, start, end)
            if not isinstance(benchmark, pd.DataFrame) or benchmark.empty:
                raise ValueError(f"benchmark data unavailable: {benchmark_id}")
            benchmark = benchmark.copy()
            if "benchmark_id" not in benchmark.columns:
                benchmark["benchmark_id"] = str(benchmark_id)
            atomic_write_parquet(benchmark, staging / "benchmark_returns.parquet", index=False)

        snapshot = provider.snapshot()
        manifest = write_bundle_manifest(
            staging,
            source_provider=source_provider
            or str(snapshot.get("provider_id", "external")),
            source_version=source_version,
            bundle_id=bundle_id,
            exporter_release=exporter_release,
            exporter_sha256=exporter_sha256,
            dataset_schemas=dataset_schemas,
            adjustment_policy=adjustment_policy,
            known_at_policy=known_at_policy,
            pit_policy=pit_policy,
            dataset_readiness=dataset_readiness,
            price_basis=price_basis,
            benchmark_id=str(benchmark_id) if benchmark_id is not None else "",
        )
        # A final existence check makes the immutability rule explicit even if
        # another process created the destination during export.
        if destination.exists():
            raise FileExistsError(f"immutable ETF bundle destination already exists: {destination}")
        staging.rename(destination)
        return destination / manifest.name


__all__ = ["atomic_write_parquet", "export_bundle"]
