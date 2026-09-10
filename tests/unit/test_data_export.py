from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.data.export import export_bundle
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.runner_support import fixture_provider


def test_export_bundle_is_manifest_locked_and_immutable(tmp_path: Path) -> None:
    destination = tmp_path / "bundle"
    manifest = export_bundle(
        fixture_provider(),
        destination,
        start="2026-01-02",
        end="2026-01-22",
        source_version="fixture-1",
    )
    assert manifest == destination / "bundle_manifest.yaml"
    provider = ParquetETFProvider(destination, require_manifest=True)
    assert len(provider.prices("2026-01-02", "2026-01-22")) > 0
    with pytest.raises(FileExistsError, match="immutable ETF bundle"):
        export_bundle(
            fixture_provider(),
            destination,
            start="2026-01-02",
            end="2026-01-22",
        )


def test_export_bundle_rejects_unknown_optional_dataset(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported ETF bundle datasets"):
        export_bundle(
            fixture_provider(),
            tmp_path / "bundle",
            start="2026-01-02",
            end="2026-01-22",
            datasets=["unknown_dataset"],
        )


def test_export_bundle_does_not_silently_drop_requested_dataset(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requested dataset etf_nav_iopv"):
        export_bundle(
            fixture_provider(),
            tmp_path / "bundle",
            start="2026-01-02",
            end="2026-01-22",
            datasets=["etf_nav_iopv"],
        )


def test_export_bundle_supports_manifest_optional_tables(tmp_path: Path) -> None:
    class Provider:
        def instrument_master(self):
            return fixture_provider().instrument_master()

        def prices(self, start: str, end: str):
            return fixture_provider().prices(start, end)

        def dataset(self, name: str, _start: str, _end: str):
            return pd.DataFrame({"trade_date": ["2026-01-02"], "value": [name]})

        def snapshot(self):
            return {"provider_id": "test"}

    destination = tmp_path / "bundle"
    export_bundle(
        Provider(),
        destination,
        start="2026-01-02",
        end="2026-01-22",
        datasets=["tracking_benchmark_returns", "underlying_calendar"],
    )
    assert (destination / "tracking_benchmark_returns.parquet").exists()
    assert (destination / "underlying_calendar.parquet").exists()
