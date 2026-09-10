"""Adapter from analysis_v2's public API to the ETF provider contract.

The adapter imports only public functions at call time.  It does not add the
neighbouring source tree to ``sys.path`` and can therefore be used with a
reviewed wheel or in a fixture test with injected loaders.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import TypeAlias

import pandas as pd

from .contracts import validate_instrument_master, validate_price_panel

MarketResult: TypeAlias = dict[str, pd.DataFrame] | pd.DataFrame
PanelLoader = Callable[[str, str], MarketResult]
InstrumentLoader = Callable[[], pd.DataFrame]
BenchmarkLoader = Callable[[str, str, str], pd.DataFrame]
DatasetLoader = Callable[[str, str, str], pd.DataFrame | None]


@dataclass
class AnalysisV2ETFProvider:
    instrument_loader: InstrumentLoader
    market_loader: PanelLoader | None = None
    benchmark_loader: BenchmarkLoader | None = None
    dataset_loader: DatasetLoader | None = None
    provider_id: str = "analysis_v2"
    api_version: str = "analysis_v2_public_api/1.0"
    _instrument_cache: pd.DataFrame | None = dataclass_field(default=None, init=False, repr=False)

    @classmethod
    def from_public_api(
        cls,
        instrument_loader: InstrumentLoader | None = None,
        *,
        symbols: list[str] | None = None,
        benchmark_loader: BenchmarkLoader | None = None,
        dataset_loader: DatasetLoader | None = None,
    ) -> AnalysisV2ETFProvider:
        """Build an adapter from analysis_v2's reviewed ETF-facing APIs.

        The loader uses ``analysis_v2.data.get_data_source().get_etf_list()``
        for the current instrument catalog and the documented
        ``data.etf_pool.load_etf_ohlcv_panel`` function for cached ETF OHLCV.
        A deployment can inject a stricter
        point-in-time instrument loader when the upstream release provides one.
        """
        from etf_strategy_admission.integrations.analysis_v2_bridge import (
            load_analysis_v2_benchmark,
            load_analysis_v2_dataset,
            load_etf_instrument_master,
            load_etf_market_panel,
        )

        def loader(start: str, end: str) -> MarketResult:
            panels = load_etf_market_panel(start, end, symbols=symbols)
            if panels is None:
                raise RuntimeError("analysis_v2 ETF market API is unavailable")
            return panels

        resolved_instrument_loader = instrument_loader or load_etf_instrument_master
        return cls(
            instrument_loader=resolved_instrument_loader,
            market_loader=loader,
            benchmark_loader=benchmark_loader or load_analysis_v2_benchmark,
            dataset_loader=dataset_loader or load_analysis_v2_dataset,
        )

    def benchmark_returns(self, benchmark_id: str, start: str, end: str) -> pd.DataFrame:
        if self.benchmark_loader is None:
            return pd.DataFrame(columns=["trade_date", "benchmark_return"])
        return self.benchmark_loader(benchmark_id, start, end).copy()

    def dataset(self, logical_name: str, start: str, end: str) -> pd.DataFrame | None:
        """Load a declared strategy dataset through an injected public loader."""
        if self.dataset_loader is None:
            return None
        frame = self.dataset_loader(logical_name, start, end)
        return frame.copy() if isinstance(frame, pd.DataFrame) else None

    def instrument_master(self) -> pd.DataFrame:
        if self._instrument_cache is None:
            frame = self.instrument_loader().copy()
            validate_instrument_master(frame)
            self._instrument_cache = frame
        return self._instrument_cache.copy()

    def prices(self, start: str, end: str) -> pd.DataFrame:
        if self.market_loader is None:
            raise RuntimeError("market_loader is required")
        panels = self.market_loader(start, end)
        frame = _market_result_to_long(panels)
        validate_price_panel(frame)
        return frame

    def calendar(self, start: str, end: str) -> pd.DataFrame:
        prices = self.prices(start, end)
        return pd.DataFrame({"trade_date": sorted(prices["trade_date"].unique())})

    def snapshot(self) -> dict[str, object]:
        instrument = self.instrument_master()
        return {
            "provider_id": self.provider_id,
            "api_version": self.api_version,
            "instrument_rows": len(instrument),
            "instrument_sha256": _frame_hash(instrument),
        }


def _market_result_to_long(panels: dict[str, pd.DataFrame]) -> pd.DataFrame:
    if isinstance(panels, pd.DataFrame):
        return _wide_etf_panel_to_long(panels)
    return _panels_to_long(panels)


def _panels_to_long(panels: dict[str, pd.DataFrame]) -> pd.DataFrame:
    if "close" not in panels:
        raise ValueError("analysis_v2 market panels must contain close")
    close = panels["close"].copy()
    if not isinstance(close.index, pd.DatetimeIndex):
        close.index = pd.to_datetime(close.index)
    rows = _stack_panel(close, "close")
    rows = rows.rename(columns={rows.columns[1]: "security_code"})
    for column in ("open", "high", "low", "amount", "volume"):
        panel = panels.get(column)
        if panel is None:
            continue
        current = panel.copy()
        if not isinstance(current.index, pd.DatetimeIndex):
            current.index = pd.to_datetime(current.index)
        long = _stack_panel(current, column)
        long = long.rename(columns={long.columns[1]: "security_code"})
        rows = rows.merge(long, on=["trade_date", "security_code"], how="left")
    if "open" not in rows:
        rows["open"] = rows["close"]
    if "amount" not in rows:
        rows["amount"] = 0.0
    rows = rows.dropna(subset=["close"])
    return rows


def _stack_panel(frame: pd.DataFrame, value_name: str) -> pd.DataFrame:
    """Stack panels across pandas 2.0 and 2.1+ implementations."""
    renamed = frame.rename_axis("trade_date")
    try:
        stacked = renamed.stack(future_stack=True)
    except TypeError:
        stacked = renamed.stack(dropna=False)
    return stacked.rename(value_name).reset_index()


def _wide_etf_panel_to_long(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize analysis_v2 ``open_CODE``/``close_CODE`` panels."""
    if frame.empty:
        return pd.DataFrame(columns=["trade_date", "security_code", "open", "close", "amount"])
    wide = frame.copy()
    wide.index = pd.to_datetime(wide.index)
    if isinstance(wide.columns, pd.MultiIndex):
        long = wide.stack(level=-1, future_stack=True).reset_index()
        long = long.rename(
            columns={long.columns[0]: "trade_date", long.columns[1]: "security_code"}
        )
        return long
    codes = sorted({str(column).rsplit("_", 1)[1] for column in wide.columns if "_" in str(column)})
    rows: list[pd.DataFrame] = []
    for code in codes:
        values = pd.DataFrame(index=wide.index)
        for field in ("open", "high", "low", "close", "volume", "amount"):
            column = f"{field}_{code}"
            if column in wide:
                values[field] = wide[column]
        if "close" not in values:
            continue
        values["trade_date"] = values.index
        values["security_code"] = code
        if "open" not in values:
            values["open"] = values["close"]
        if "amount" not in values:
            values["amount"] = 0.0
        rows.append(values.reset_index(drop=True))
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def _frame_hash(frame: pd.DataFrame) -> str:
    ordered = frame.sort_index(axis=1).sort_values(list(frame.columns)).reset_index(drop=True)
    return hashlib.sha256(
        pd.util.hash_pandas_object(ordered, index=True).values.tobytes()
    ).hexdigest()
