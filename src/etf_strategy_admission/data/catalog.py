"""Minimal data catalog and snapshot implementation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yaml

from ..models import DataSnapshot
from .contracts import ETFDataProvider, validate_instrument_master, validate_price_panel


@dataclass(frozen=True)
class DatasetSpec:
    logical_name: str
    schema_version: str
    known_at_rule: str
    producer: str = "fixture"
    uri: str = ""
    required_columns: tuple[str, ...] = ()
    optional: bool = False


def load_dataset_specs(path: str | Path) -> tuple[DatasetSpec, ...]:
    """Load the versioned ETF data catalog without touching market data."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != "etf_data_catalog/1.0":
        raise ValueError("unsupported ETF data catalog schema")
    datasets = raw.get("datasets", [])
    if not isinstance(datasets, list):
        raise ValueError("data catalog datasets must be a list")
    result: list[DatasetSpec] = []
    for item in datasets:
        if not isinstance(item, dict):
            raise ValueError("data catalog entry must be a mapping")
        result.append(
            DatasetSpec(
                logical_name=str(item["logical_name"]),
                schema_version=str(item["schema_version"]),
                known_at_rule=str(item["known_at_rule"]),
                producer=str(item.get("producer", "analysis_v2")),
                uri=str(item.get("uri", "")),
                required_columns=tuple(str(column) for column in item.get("required_columns", [])),
                optional=bool(item.get("optional", False)),
            )
        )
    return tuple(result)


class DataCatalog:
    def __init__(self, provider: ETFDataProvider, datasets: tuple[DatasetSpec, ...] = ()) -> None:
        self.provider = provider
        self.datasets = datasets

    def load_frames(
        self,
        start: str,
        end: str,
        *,
        frames: dict[str, pd.DataFrame] | None = None,
    ) -> dict[str, pd.DataFrame]:
        """Load the core frame once and resolve declared extra datasets."""
        loaded_frames = dict(frames or {})
        if "etf_instrument_master" not in loaded_frames:
            loaded_frames["etf_instrument_master"] = self.provider.instrument_master()
        if "etf_market_daily" not in loaded_frames:
            loaded_frames["etf_market_daily"] = self.provider.prices(start, end)
        aliases = {
            "prices": "etf_market_daily",
            "market_daily": "etf_market_daily",
            "instruments": "etf_instrument_master",
        }
        for dataset in self.datasets:
            name = aliases.get(dataset.logical_name, dataset.logical_name)
            if name in loaded_frames:
                continue
            loader = getattr(self.provider, "dataset", None)
            if callable(loader):
                loaded = loader(dataset.logical_name, start, end)
                if loaded is not None:
                    loaded_frames[name] = loaded
        return loaded_frames

    def freeze(
        self,
        start: str,
        end: str,
        *,
        frames: dict[str, pd.DataFrame] | None = None,
    ) -> DataSnapshot:
        loaded_frames = self.load_frames(start, end, frames=frames)
        instrument = loaded_frames["etf_instrument_master"]
        prices = loaded_frames["etf_market_daily"]
        instrument_spec = next(
            (item for item in self.datasets if item.logical_name == "etf_instrument_master"),
            None,
        )
        validate_instrument_master(
            instrument,
            version="2.0"
            if instrument_spec is not None and instrument_spec.schema_version.endswith("/2.0")
            else "1.0",
        )
        validate_price_panel(prices)
        provider_snapshot = self.provider.snapshot()
        aliases = {
            "prices": "etf_market_daily",
            "market_daily": "etf_market_daily",
            "instruments": "etf_instrument_master",
        }
        core_frames = {
            "etf_instrument_master": instrument,
            "etf_market_daily": prices,
        }
        dataset_records: dict[str, dict[str, object]] = {}
        for dataset in self.datasets:
            name = aliases.get(dataset.logical_name, dataset.logical_name)
            frame = loaded_frames.get(name)
            if frame is None:
                frame = core_frames.get(name)
            if frame is None:
                if not dataset.optional:
                    raise ValueError(f"catalog dataset not loaded: {dataset.logical_name}")
                continue
            missing = sorted(set(dataset.required_columns) - set(frame.columns))
            if missing:
                raise ValueError(
                    f"catalog dataset {dataset.logical_name} missing columns: {missing}"
                )
            dataset_records[dataset.logical_name] = {
                **dataset.__dict__,
                "row_count": len(frame),
                "data_sha256": _frame_hash(frame),
            }
        payload = {
            "instrument_sha256": _frame_hash(instrument),
            "price_sha256": _frame_hash(prices),
            "start": start,
            "end": end,
            "datasets": dataset_records,
            "provider_snapshot": provider_snapshot,
        }
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()
        return DataSnapshot(
            snapshot_id=f"snapshot_{fingerprint[:12]}",
            datasets=dataset_records,
            fingerprint=fingerprint,
            status="PASS",
            provider_snapshot=provider_snapshot,
        )


def _frame_hash(frame: pd.DataFrame) -> str:
    pandas_frame = frame.copy()
    if "trade_date" in pandas_frame:
        pandas_frame["trade_date"] = pandas_frame["trade_date"].astype(str)
    if "listing_date" in pandas_frame:
        pandas_frame["listing_date"] = pandas_frame["listing_date"].astype(str)
    pandas_frame = (
        pandas_frame.sort_index(axis=1)
        .sort_values(list(pandas_frame.columns))
        .reset_index(drop=True)
    )
    return hashlib.sha256(
        pd.util.hash_pandas_object(pandas_frame, index=True).values.tobytes()
    ).hexdigest()
