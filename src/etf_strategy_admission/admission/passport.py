"""ETF strategy admission passport schema (dual-SHA256: logic_sha256 + weights_sha256)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..primitives import atomic_write_text

ETF_PASSPORT_SCHEMA = "etf_strategy_passport/1.0"


@dataclass(frozen=True)
class ETFStrategyPassport:
    schema_version: str
    verdict: str  # "PASS" | "WATCH" | "REJECT"
    strategy_id: str
    strategy_version: str
    profile_id: str
    experiment_family: str
    logic_sha256: str
    weights_sha256: str
    weights_path: str
    data_snapshot_sha256: str
    trial_count_ledger: int
    trial_count_upstream: int
    trial_count_used: int
    orthogonality_scope: str
    benchmark_mode: str
    recommended_weight_range: tuple[float, float]
    gate_summary: dict[str, Any]
    soft_warnings: tuple[str, ...]
    reasons: tuple[str, ...]
    issued_at: str
    expires_at: str

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["recommended_weight_range"] = list(self.recommended_weight_range)
        payload["soft_warnings"] = list(self.soft_warnings)
        payload["reasons"] = list(self.reasons)
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False, allow_nan=False) + "\n"

    def save(self, path: str | Path) -> Path:
        out = Path(path)
        atomic_write_text(out, self.to_json())
        return out

    def passport_sha256(self) -> str:
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()
