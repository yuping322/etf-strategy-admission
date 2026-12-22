"""Append-only JSONL TrialLedger to prevent silent trial-count resets in ETF DSR/PBO."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TrialRecord:
    timestamp: str
    experiment_family: str
    strategy_id: str
    strategy_version: str
    profile_id: str
    verdict: str
    sharpe: float
    upstream_trials_reported: int
    effective_trials_used: int
    logic_sha256: str
    meta: dict[str, Any]


class TrialLedger:
    """Append-only JSONL ledger tracking historical ETF admission trials per experiment family."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load_records(self, *, experiment_family: str | None = None) -> list[TrialRecord]:
        if not self.path.exists():
            return []
        out: list[TrialRecord] = []
        for idx, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"corrupt trial ledger JSONL at line {idx}: {exc}") from exc
            if not isinstance(raw, dict):
                raise ValueError(f"trial ledger line {idx} is not a JSON object")
            fam = str(raw.get("experiment_family", ""))
            if experiment_family is not None and fam != experiment_family:
                continue
            out.append(
                TrialRecord(
                    timestamp=str(raw.get("timestamp", "")),
                    experiment_family=fam,
                    strategy_id=str(raw.get("strategy_id", "")),
                    strategy_version=str(raw.get("strategy_version", "")),
                    profile_id=str(raw.get("profile_id", "")),
                    verdict=str(raw.get("verdict", "")),
                    sharpe=float(raw.get("sharpe", 0.0)),
                    upstream_trials_reported=int(raw.get("upstream_trials_reported", 0)),
                    effective_trials_used=int(raw.get("effective_trials_used", 1)),
                    logic_sha256=str(raw.get("logic_sha256", "")),
                    meta=dict(raw.get("meta", {}) or {}),
                )
            )
        return out

    def count_trials(self, *, experiment_family: str) -> int:
        return len(self.load_records(experiment_family=experiment_family))

    def effective_trial_count(
        self,
        *,
        experiment_family: str,
        upstream_trials: int = 0,
    ) -> tuple[int, int, int]:
        """Compute (ledger_count_including_current, upstream_floor, effective_trials).

        Enforces monotonicity: a subsequent run for the same experiment_family cannot
        lower a previously reported upstream trial count.
        """
        prior = self.load_records(experiment_family=experiment_family)
        ledger_next = len(prior) + 1
        prior_max_upstream = max((r.upstream_trials_reported for r in prior), default=0)
        upstream_floor = max(0, int(upstream_trials), prior_max_upstream)
        effective = max(1, ledger_next, upstream_floor)
        return ledger_next, upstream_floor, effective

    def record(
        self,
        *,
        experiment_family: str,
        strategy_id: str,
        strategy_version: str,
        profile_id: str,
        verdict: str,
        sharpe: float,
        upstream_trials_reported: int = 0,
        effective_trials_used: int = 1,
        logic_sha256: str = "",
        meta: dict[str, Any] | None = None,
    ) -> TrialRecord:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rec = TrialRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            experiment_family=str(experiment_family),
            strategy_id=str(strategy_id),
            strategy_version=str(strategy_version),
            profile_id=str(profile_id),
            verdict=str(verdict),
            sharpe=float(sharpe),
            upstream_trials_reported=max(0, int(upstream_trials_reported)),
            effective_trials_used=max(1, int(effective_trials_used)),
            logic_sha256=str(logic_sha256),
            meta=dict(meta or {}),
        )
        line = json.dumps(asdict(rec), ensure_ascii=False, allow_nan=False) + "\n"
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(line)
        return rec
