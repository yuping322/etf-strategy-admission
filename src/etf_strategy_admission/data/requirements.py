"""Versioned strategy data requirement manifests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from ..artifacts import sha256_json
from ..core.parsing import normalize_trade_date
from ..primitives import parse_strict_bool


@dataclass(frozen=True)
class DataRequirements:
    strategy_id: str
    strategy_version: str
    raw: dict[str, Any]
    sha256: str

    @property
    def dataset_fields(self) -> dict[str, tuple[str, ...]]:
        """Fields declared by the strategy and therefore exposed in its View."""
        result: dict[str, tuple[str, ...]] = {}
        for dataset in self.raw.get("datasets", []):
            if not isinstance(dataset, dict):
                continue
            name = str(dataset.get("logical_name", ""))
            if name:
                result[name] = tuple(str(field) for field in dataset.get("fields", []))
        return result

    def validate(
        self,
        *,
        frames: Mapping[str, pd.DataFrame] | None = None,
        prices: pd.DataFrame | None = None,
        instruments: pd.DataFrame | None = None,
    ) -> list[str]:
        """Validate required fields and minimum history before strategy execution."""
        issues: list[str] = []
        resolved = dict(frames or {})
        # Preserve the old call shape for external callers.
        if prices is not None:
            resolved.setdefault("etf_market_daily", prices)
        if instruments is not None:
            resolved.setdefault("etf_instrument_master", instruments)
        for dataset in self.raw.get("datasets", []):
            if not isinstance(dataset, dict) or not parse_strict_bool(
                dataset.get("required", False), field_name="required"
            ):
                continue
            name = str(dataset.get("logical_name", ""))
            frame = resolved.get(name)
            if frame is None:
                issues.append(f"{name}:dataset_unavailable")
                continue
            if frame.empty:
                issues.append(f"{name}:dataset_empty")
                continue
            fields = [str(field) for field in dataset.get("fields", [])]
            missing = sorted(set(fields) - set(frame.columns))
            if missing:
                issues.append(f"{name}:missing_fields:{','.join(missing)}")
            minimum = int(dataset.get("min_history_sessions", 0) or 0)
            if minimum > 0 and "trade_date" in frame:
                dates = normalize_trade_date(frame["trade_date"])
                if "security_code" in frame:
                    counts = (
                        frame.assign(_requirements_trade_date=dates)
                        .groupby("security_code")["_requirements_trade_date"]
                        .nunique()
                    )
                    insufficient = counts.empty or (counts < minimum).any()
                else:
                    insufficient = dates.nunique() < minimum
                if insufficient:
                    issues.append(f"{name}:min_history_sessions:{minimum}")
        pit = self.raw.get("pit", {})
        if isinstance(pit, dict) and parse_strict_bool(
            pit.get("require_effective_interval", False),
            field_name="require_effective_interval",
        ):
            master = resolved.get("etf_instrument_master")
            if master is None or "listing_date" not in master.columns:
                issues.append("etf_instrument_master:listing_history_missing")
        return issues


def load_data_requirements(
    path: str | Path, *, strategy_id: str, strategy_version: str
) -> DataRequirements:
    requirement_path = Path(path)
    raw = yaml.safe_load(requirement_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != "strategy_data_requirements/1.0":
        raise ValueError(f"unsupported strategy data requirements schema: {requirement_path}")
    if (
        str(raw.get("strategy_id")) != strategy_id
        or str(raw.get("strategy_version")) != strategy_version
    ):
        raise ValueError(f"strategy data requirement identity mismatch: {requirement_path}")
    datasets = raw.get("datasets")
    if not isinstance(datasets, list):
        raise ValueError(f"strategy data requirements datasets must be a list: {requirement_path}")
    for dataset in datasets:
        if not isinstance(dataset, dict):
            raise ValueError(
                f"strategy data requirement dataset must be a mapping: {requirement_path}"
            )
        logical_name = str(dataset.get("logical_name", ""))
        if not logical_name:
            raise ValueError(
                f"strategy data requirement logical_name is required: {requirement_path}"
            )
        if "required" in dataset:
            parse_strict_bool(dataset.get("required"), field_name="required")
        fields = dataset.get("fields", [])
        if not isinstance(fields, list) or any(not str(field) for field in fields):
            raise ValueError(f"strategy data requirement fields must be a list: {requirement_path}")
        minimum = int(dataset.get("min_history_sessions", 0) or 0)
        if minimum < 0:
            raise ValueError(
                "strategy data requirement min_history_sessions must be non-negative: "
                f"{requirement_path}"
            )
        if not str(dataset.get("known_at_policy", "")):
            raise ValueError(
                f"strategy data requirement known_at_policy is required: {requirement_path}"
            )
    factors = raw.get("factors", [])
    if not isinstance(factors, list):
        raise ValueError(f"strategy data requirements factors must be a list: {requirement_path}")
    pit = raw.get("pit")
    if not isinstance(pit, dict):
        raise ValueError(f"strategy data requirements pit must be a mapping: {requirement_path}")
    if "require_effective_interval" in pit:
        parse_strict_bool(
            pit.get("require_effective_interval"),
            field_name="require_effective_interval",
        )
    if parse_strict_bool(pit.get("allow_future_rows", False), field_name="allow_future_rows"):
        raise ValueError(f"strategy data requirements cannot allow future rows: {requirement_path}")
    return DataRequirements(strategy_id, strategy_version, raw, sha256_json(raw))
