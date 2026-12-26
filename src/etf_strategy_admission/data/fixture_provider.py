"""Small deterministic provider used by unit and integration tests."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import pandas as pd

from ..core.parsing import normalize_trade_date


@dataclass
class FixtureProvider:
    instruments: pd.DataFrame
    price_panel: pd.DataFrame

    def instrument_master(self) -> pd.DataFrame:
        return self.instruments.copy()

    def prices(self, start: str, end: str) -> pd.DataFrame:
        frame = self.price_panel.copy()
        frame["trade_date"] = normalize_trade_date(frame["trade_date"])
        mask = frame["trade_date"].between(pd.Timestamp(start), pd.Timestamp(end))
        return frame.loc[mask].copy()

    def calendar(self, start: str, end: str) -> pd.DataFrame:
        dates = pd.date_range(start, end, freq="B")
        return pd.DataFrame({"trade_date": dates})

    def benchmark_returns(self, benchmark_id: str, start: str, end: str) -> pd.DataFrame:
        if benchmark_id == "cash":
            dates = pd.date_range(start, end, freq="B")
            return pd.DataFrame({"trade_date": dates, "benchmark_return": 0.0})
        return pd.DataFrame(columns=["trade_date", "benchmark_return"])

    def snapshot(self) -> dict[str, object]:
        payload = pd.util.hash_pandas_object(self.price_panel, index=True).values.tobytes()
        return {
            "provider_id": "fixture",
            "snapshot_sha256": hashlib.sha256(payload).hexdigest(),
            "price_rows": len(self.price_panel),
            "instrument_rows": len(self.instruments),
        }
