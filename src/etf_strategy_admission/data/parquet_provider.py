"""Provider for an externally prepared ETF data bundle.

The bundle is intentionally boring: one instrument master and one market
table.  This makes it possible to download/prepare data on another machine,
copy the bundle, and run admission without any network access here.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd

from ..core.io import read_table
from ..core.parsing import normalize_trade_date, require_trade_date
from .bundle import verify_bundle_manifest
from .contracts import validate_instrument_master, validate_price_panel


class ParquetETFProvider:
    def __init__(self, root: str | Path, *, require_manifest: bool = False) -> None:
        self.root = Path(root)
        manifest_path = self.root / "bundle_manifest.yaml"
        self._manifest_receipt: dict[str, object] = {
            "status": "UNLOCKED",
            "issues": ["bundle_manifest_missing"],
        }
        if manifest_path.exists():
            self._manifest_receipt = verify_bundle_manifest(self.root, manifest_path)
            if self._manifest_receipt["status"] != "PASS":
                raise ValueError(
                    f"ETF bundle manifest verification failed: {self._manifest_receipt}"
                )
        elif require_manifest:
            raise FileNotFoundError(f"ETF bundle manifest required: {manifest_path}")
        self._instruments = _read_table(self.root / "instrument_master")
        self._prices = _read_table(self.root / "etf_market_daily")
        validate_instrument_master(self._instruments)
        validate_price_panel(self._prices)

    @property
    def price_basis(self) -> str:
        return str(self._manifest_receipt.get("price_basis", "") or "qfq_legacy")

    def instrument_master(self) -> pd.DataFrame:
        return self._instruments.copy()

    def prices(self, start: str, end: str) -> pd.DataFrame:
        dates = normalize_trade_date(self._prices["trade_date"])
        start_ts = require_trade_date(start, "start")
        end_ts = require_trade_date(end, "end")
        return self._prices.loc[dates.between(start_ts, end_ts)].copy()

    def calendar(self, start: str, end: str) -> pd.DataFrame:
        frame = self.prices(start, end)
        if frame.empty:
            return pd.DataFrame(columns=["trade_date"])
        return pd.DataFrame(
            {"trade_date": sorted(normalize_trade_date(frame["trade_date"]).unique())}
        )

    def dataset(self, logical_name: str, start: str, end: str) -> pd.DataFrame | None:
        """Load an explicitly catalogued non-core table from the bundle."""
        paths = {
            "etf_nav_iopv": "nav_iopv",
            "etf_benchmark_daily": "benchmark_returns",
            "etf_market_intraday": "etf_market_intraday",
            "index_market_daily": "index_market_daily",
            "regime_daily": "regime_daily",
            "industry_membership": "industry_membership",
            "cross_border_calendar": "cross_border_calendar",
            "corporate_actions": "corporate_actions",
            "macro_bond_yield": "macro_bond_yield",
            "index_valuation": "index_valuation",
            "macro_fx_usdcny": "macro_fx_usdcny",
            "etf_share_flow": "etf_share_flow",
            "etf_nav_premium": "etf_nav_premium",
            "etf_option_iv_surface": "etf_option_iv_surface",
        }
        stem = paths.get(logical_name)
        if stem is None:
            return None
        path = self.root / stem
        if not _exists(path):
            if logical_name == "etf_nav_iopv" and _exists(self.root / "etf_nav_iopv"):
                path = self.root / "etf_nav_iopv"
            else:
                return None
        frame = _read_table(path)
        if logical_name == "corporate_actions" and self.price_basis == "qfq_legacy":
            if not frame.empty:
                raise ValueError(
                    "qfq_legacy_conflicts_with_corporate_actions: refusing to load "
                    "non-empty corporate_actions on a qfq_legacy bundle"
                )
            return None
        if "trade_date" in frame.columns:
            dates = normalize_trade_date(frame["trade_date"])
            start_ts = require_trade_date(start, "start")
            end_ts = require_trade_date(end, "end")
            frame = frame.loc[dates.between(start_ts, end_ts)].copy()
        elif "ex_date" in frame.columns:
            dates = normalize_trade_date(frame["ex_date"])
            start_ts = require_trade_date(start, "start")
            end_ts = require_trade_date(end, "end")
            frame = frame.loc[dates.between(start_ts, end_ts)].copy()
        return frame

    def benchmark_returns(self, benchmark_id: str, start: str, end: str) -> pd.DataFrame:
        path = self.root / "benchmark_returns"
        if not _exists(path):
            return pd.DataFrame(columns=["trade_date", "benchmark_return"])
        frame = _read_table(path)
        required = {"benchmark_id", "trade_date", "benchmark_return"}
        if not required.issubset(frame.columns):
            return pd.DataFrame(columns=["trade_date", "benchmark_return"])
        dates = normalize_trade_date(frame["trade_date"])
        start_ts = require_trade_date(start, "start")
        end_ts = require_trade_date(end, "end")
        return frame.loc[
            frame["benchmark_id"].eq(benchmark_id) & dates.between(start_ts, end_ts),
            ["trade_date", "benchmark_return"],
        ].copy()

    def tracking_benchmark_returns(self, start: str, end: str) -> pd.DataFrame:
        path = self.root / "tracking_benchmark_returns"
        if not _exists(path):
            return pd.DataFrame(columns=["trade_date", "security_code", "benchmark_return"])
        frame = _read_table(path)
        required = {"trade_date", "security_code", "benchmark_return"}
        if not required.issubset(frame.columns):
            return pd.DataFrame(columns=["trade_date", "security_code", "benchmark_return"])
        dates = normalize_trade_date(frame["trade_date"])
        start_ts = require_trade_date(start, "start")
        end_ts = require_trade_date(end, "end")
        return frame.loc[
            dates.between(start_ts, end_ts),
            ["trade_date", "security_code", "benchmark_return"],
        ].copy()

    def underlying_calendar(self, start: str, end: str) -> pd.DataFrame:
        """Load an optional cross-border underlying-market calendar."""
        path = self.root / "underlying_calendar"
        if not _exists(path):
            return pd.DataFrame(columns=["trade_date", "market_open"])
        frame = _read_table(path)
        required = {"trade_date", "market_open"}
        if not required.issubset(frame.columns):
            return pd.DataFrame(columns=["trade_date", "market_open"])
        dates = normalize_trade_date(frame["trade_date"])
        start_ts = require_trade_date(start, "start")
        end_ts = require_trade_date(end, "end")
        return frame.loc[
            dates.between(start_ts, end_ts),
            ["trade_date", "market_open"],
        ].copy()

    def snapshot(self) -> dict[str, object]:
        return {
            "provider_id": "parquet_bundle",
            "root": str(self.root),
            "bundle_manifest": self._manifest_receipt,
            "instrument_sha256": _frame_hash(self._instruments),
            "price_sha256": _frame_hash(self._prices),
            "instrument_rows": len(self._instruments),
            "price_rows": len(self._prices),
        }


def _exists(path: Path) -> bool:
    return (
        path.exists() or path.with_suffix(".parquet").exists() or path.with_suffix(".csv").exists()
    )


def _read_table(path: Path) -> pd.DataFrame:
    if path.exists() and (path.is_dir() or path.suffix in {".parquet", ".csv"}):
        return read_table(path)
    for suffix in (".parquet", ".csv"):
        candidate = path.with_suffix(suffix)
        if candidate.exists():
            return read_table(candidate)
    raise FileNotFoundError(f"ETF data bundle table not found: {path}")


def _frame_hash(frame: pd.DataFrame) -> str:
    ordered = frame.copy()
    for column in ("trade_date", "listing_date", "delisting_date"):
        if column in ordered:
            ordered[column] = ordered[column].astype(str)
    ordered = ordered.sort_index(axis=1).sort_values(list(ordered.columns)).reset_index(drop=True)
    digest = pd.util.hash_pandas_object(ordered, index=True).to_numpy().tobytes()
    return hashlib.sha256(digest).hexdigest()
