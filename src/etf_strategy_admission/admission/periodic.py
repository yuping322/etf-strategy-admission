"""Longitudinal/periodic strategy review."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..artifacts import (
    artifact_hashes,
    base_manifest,
    prepare_run,
    publish_run,
    sha256_json,
    write_json,
)
from ..core.hashing import hash_frame_canonical as _hash_frame
from ..core.io import atomic_write_csv, atomic_write_parquet, atomic_write_text
from ..core.parsing import normalize_trade_date
from ..review.metrics import metrics
from ..rules import RuleSet, load_rules


def _parse_strict_bool(values: pd.Series) -> pd.Series:
    def _one(value: Any) -> bool:
        if pd.isna(value):
            return False
        if isinstance(value, (bool, np.bool_)):
            return bool(value)
        if isinstance(value, (int, np.integer, float, np.floating)):
            return bool(value != 0)
        text = str(value).strip().lower()
        if text in {"true", "1", "yes", "y", "t"}:
            return True
        if text in {"false", "0", "no", "n", "f", "", "none", "nan", "null"}:
            return False
        return False

    return pd.Series([_one(v) for v in values], index=values.index, dtype=bool)


@dataclass(frozen=True)
class PeriodicReviewResult:
    strategy_id: str
    strategy_version: str
    recommendation: str
    reasons: tuple[str, ...]
    board: pd.DataFrame


def review_forward_periodically(
    daily_pnl: pd.DataFrame,
    *,
    strategy_id: str,
    strategy_version: str,
    previous_status: str = "paper",
    rule_set: RuleSet | None = None,
) -> PeriodicReviewResult:
    """Apply the official 20/60/120-session forward gate.

    Only rows explicitly marked ``valid_forward_session`` count.  The
    20-session threshold is a warning, 60 sessions produce the first formal
    conclusion, and 120 sessions are merely eligible for a lifecycle upgrade
    review; no Sharpe threshold promotes a strategy automatically.
    """
    frame = daily_pnl.copy()
    gates = (rule_set or load_rules()).forward_gates
    review_sessions = int(gates.get("review_sessions", 60))
    upgrade_sessions = int(gates.get("upgrade_sessions", 120))
    # Preserve the v1 API's historical thresholds when no explicit RuleSet is
    # supplied.  Official v2 callers pass the frozen RuleSet and therefore
    # use only versioned values.
    drawdown_degrade = float(gates.get("drawdown_degrade", -0.20)) if rule_set else -0.20
    drawdown_kill = float(gates.get("drawdown_kill", -0.35)) if rule_set else -0.35
    data_validity_min = float(gates.get("data_validity_min", 0.98)) if rule_set else 0.98
    fill_ratio_min = float(
        (rule_set.common_paper_gates if rule_set is not None else {}).get("fill_ratio_watch", 0.30)
    )
    if "valid_forward_session" in frame.columns:
        mask = _parse_strict_bool(frame["valid_forward_session"])
        valid = frame.loc[mask].copy()
    else:
        mask = pd.Series(True, index=frame.index, dtype=bool)
        valid = frame
    n_valid = len(valid)
    reasons: list[str] = []
    hard_blocks: list[str] = []
    if "incident_code" in frame.columns:
        hard_blocks.extend(
            str(value)
            for value in frame["incident_code"].dropna()
            if str(value).strip() and str(value).lower() not in {"none", "ok"}
        )
    if "accounting_status" in frame.columns and (frame["accounting_status"] != "PASS").any():
        hard_blocks.append("accounting_status_not_pass")
    if "data_valid" in frame.columns:
        explicit = _parse_strict_bool(frame["data_valid"])
        data_rate = float(explicit.mean()) if len(frame) else 0.0
    elif "valid_forward_session" in frame.columns:
        # A missing explicit data flag is conservatively represented by the
        # session validity flag.  Invalid/recovery sessions must not vanish
        # from the denominator merely because they cannot contribute PnL.
        data_rate = float(mask.mean()) if len(frame) else 0.0
    else:
        data_rate = 1.0 if len(frame) else 0.0
    if hard_blocks:
        reasons.append("unresolved_p0_incident")
    if data_rate < data_validity_min:
        reasons.append("data_validity_below_rule_minimum")

    # Drawdown circuit-breaker and P0 incident checks run BEFORE sample-size
    # gates so an early blow-up or P0 incident is never masked as
    # InsufficientSample.
    valid_metrics = metrics(valid)
    drawdown = float(valid_metrics.get("max_drawdown", 0.0))
    if drawdown <= drawdown_kill:
        recommendation = "Kill"
        reasons.append("drawdown_kill_rule")
    elif drawdown <= drawdown_degrade:
        recommendation = "Degrade"
        reasons.append("drawdown_degrade_rule")
    elif hard_blocks:
        recommendation = "Watch"
        if n_valid < 20:
            reasons.append("forward_sessions_insufficient")
        elif n_valid < review_sessions:
            reasons.append("formal_review_at_60_sessions")
    elif n_valid < 20:
        recommendation = "InsufficientSample"
        reasons.append("forward_sessions_insufficient")
    elif n_valid < review_sessions:
        recommendation = "Watch"
        reasons.append("formal_review_at_60_sessions")
    else:
        fill_series = (
            pd.to_numeric(valid["fill_ratio"], errors="coerce")
            if "fill_ratio" in valid.columns
            else pd.Series([1.0] * max(n_valid, 1))
        )
        fill_ratio = float(fill_series.mean())
        if fill_ratio < fill_ratio_min:
            reasons.append("fill_ratio_below_rule_minimum")
        recommendation = "Watch" if reasons else "Continue"

    if (
        previous_status in {"degrade", "retired", "killed"}
        and n_valid >= review_sessions
        and recommendation != "Kill"
    ):
        recommendation = "RetainStatus"
        reasons.append("lifecycle_status_blocks_upgrade")
    board = pd.DataFrame(
        [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "valid_forward_sessions": n_valid,
                "review_threshold": review_sessions,
                "upgrade_eligible": n_valid >= upgrade_sessions,
                "data_validity": data_rate,
                "recommendation": recommendation,
                "previous_status": previous_status,
                "reason_codes": ";".join(dict.fromkeys(reasons + hard_blocks)),
                **valid_metrics,
            }
        ]
    )
    return PeriodicReviewResult(
        strategy_id,
        strategy_version,
        recommendation,
        tuple(dict.fromkeys(reasons + hard_blocks)),
        board,
    )


def run_periodic_review(
    daily_pnl: pd.DataFrame,
    *,
    output_root: Path,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    previous_status: str = "paper",
    cadence: str = "month",
    min_sessions: int = 20,
    forward: bool = False,
    rule_set: RuleSet | None = None,
    evidence_set_id: str = "",
) -> Path:
    """Write an immutable periodic-review run with input and output hashes."""
    staging, final = prepare_run(output_root, run_id)
    config_hash = sha256_json(
        {
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
            "previous_status": previous_status,
            "cadence": cadence,
            "min_sessions": min_sessions,
            "forward": forward,
            "rule_set_id": rule_set.rule_set_id if rule_set is not None else "",
            "rule_set_sha256": rule_set.sha256 if rule_set is not None else "",
            "evidence_set_id": evidence_set_id,
        }
    )
    try:
        result = (
            review_forward_periodically(
                daily_pnl,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                previous_status=previous_status,
                rule_set=rule_set,
            )
            if forward
            else review_strategy_periodically(
                daily_pnl,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                previous_status=previous_status,
                min_sessions=min_sessions,
            )
        )
        board = longitudinal_board(daily_pnl, cadence=cadence, min_sessions=min_sessions)
        atomic_write_parquet(staging / "input_daily_pnl.parquet", daily_pnl, index=False)
        atomic_write_csv(staging / "periodic_review.csv", result.board, index=False)
        atomic_write_csv(staging / "longitudinal_board.csv", board, index=False)
        write_json(
            staging / "result.json",
            {
                "run_id": run_id,
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "recommendation": result.recommendation,
                "reasons": list(result.reasons),
                "input_sha256": _hash_frame(daily_pnl),
                "evidence_set_id": evidence_set_id,
            },
        )
        atomic_write_text(
            staging / "report.md",
            "# ETF Periodic Review\n\n"
            f"- Strategy: `{strategy_id}/{strategy_version}`\n"
            f"- Recommendation: `{result.recommendation}`\n"
            f"- Reasons: `{';'.join(result.reasons)}`\n",
            encoding="utf-8",
        )
        manifest = base_manifest(run_id, "periodic_review", config_hash)
        manifest["input_sha256"] = _hash_frame(daily_pnl)
        manifest["evidence_set_id"] = evidence_set_id
        manifest["cadence"] = cadence
        if rule_set is not None:
            manifest["rule_set"] = {
                "rule_set_id": rule_set.rule_set_id,
                "rule_set_sha256": rule_set.sha256,
                "metrics_version": rule_set.metrics_version,
            }
        write_json(
            staging / "run_status.json",
            {"run_id": run_id, "status": "COMPLETE", "errors": []},
        )
        manifest["artifacts"] = artifact_hashes(staging)
        write_json(staging / "manifest.json", manifest)
        publish_run(staging, final)
        return final
    except Exception as exc:
        if staging.exists():
            write_json(
                staging / "run_status.json",
                {"run_id": run_id, "status": "FAILED", "errors": [str(exc)]},
            )
        raise


def longitudinal_board(
    daily_pnl: pd.DataFrame,
    *,
    cadence: str = "month",
    min_sessions: int = 5,
) -> pd.DataFrame:
    """Create deterministic daily/weekly/monthly/quarterly forward boards."""
    if cadence not in {"day", "week", "month", "quarter"}:
        raise ValueError("cadence must be day, week, month or quarter")
    if daily_pnl.empty or "trade_date" not in daily_pnl:
        return pd.DataFrame(
            [{"period_label": cadence, "n_observations": 0, "evidence_status": "data_missing"}]
        )
    frame = daily_pnl.copy()
    frame["trade_date"] = normalize_trade_date(frame["trade_date"])
    if cadence == "day":
        frame["period_label"] = frame["trade_date"].dt.strftime("%Y-%m-%d")
    elif cadence == "week":
        frame["period_label"] = frame["trade_date"].dt.to_period("W").astype(str)
    elif cadence == "month":
        frame["period_label"] = frame["trade_date"].dt.to_period("M").astype(str)
    else:
        frame["period_label"] = frame["trade_date"].dt.to_period("Q").astype(str)
    rows = []
    for label, group in frame.groupby("period_label", sort=True):
        row = {
            "period_label": label,
            "n_observations": int(len(group)),
            "evidence_status": "ok" if len(group) >= min_sessions else "insufficient_sample",
            "strategy_id": group["strategy_id"].iloc[0] if "strategy_id" in group else "",
            "strategy_version": group["strategy_version"].iloc[0]
            if "strategy_version" in group
            else "",
            **metrics(group),
        }
        rows.append(row)
    return pd.DataFrame(rows)


def review_strategy_periodically(
    daily_pnl: pd.DataFrame,
    *,
    strategy_id: str,
    strategy_version: str,
    previous_status: str = "paper",
    min_sessions: int = 20,
    degrade_drawdown: float = -0.20,
    kill_drawdown: float = -0.35,
) -> PeriodicReviewResult:
    """Review frozen strategy evidence without changing its parameters."""
    reasons: list[str] = []
    if len(daily_pnl) < min_sessions:
        reasons.append("forward_sessions_insufficient")
    if (
        not daily_pnl.empty
        and float(daily_pnl.get("capital_usage", pd.Series([0.0])).max()) > 1.000000001
    ):
        reasons.append("capital_usage_exceeded")
    if not daily_pnl.empty and float(daily_pnl.get("fill_ratio", pd.Series([1.0])).mean()) < 0.30:
        reasons.append("fill_ratio_low")
    drawdown = float(metrics(daily_pnl).get("max_drawdown", 0.0))
    recommendation = "Continue" if not reasons else "Watch"
    if drawdown <= kill_drawdown:
        recommendation = "Kill"
        reasons.append("drawdown_kill_threshold")
    elif drawdown <= degrade_drawdown:
        recommendation = "Degrade"
        reasons.append("drawdown_degrade_threshold")
    if previous_status in {"degrade", "retired", "killed"} and recommendation != "Kill":
        recommendation = "RetainStatus"
        reasons.append("lifecycle_status_blocks_upgrade")
    board = pd.DataFrame(
        [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "sessions": len(daily_pnl),
                "recommendation": recommendation,
                "previous_status": previous_status,
                "evidence_status": "ok"
                if len(daily_pnl) >= min_sessions
                else "insufficient_sample",
                **metrics(daily_pnl),
                "reason_codes": ";".join(reasons),
            }
        ]
    )
    return PeriodicReviewResult(
        strategy_id, strategy_version, recommendation, tuple(reasons), board
    )


PERIOD_SPEC_SCHEMA_VERSION = "etf_period_spec/1.0"


def load_period_spec(path: str | Path) -> tuple[dict[str, object], str]:
    """Load and digest-pin config/period_spec.yaml (F-07)."""
    import hashlib

    import yaml

    spec_path = Path(path).expanduser().resolve()
    raw_bytes = spec_path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    raw = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != PERIOD_SPEC_SCHEMA_VERSION:
        raise ValueError(f"unsupported period_spec schema in {spec_path}")
    windows = raw.get("windows")
    if not isinstance(windows, dict) or not windows:
        raise ValueError(f"period_spec windows missing in {spec_path}")
    return raw, digest


def period_spec_digest(path: str | Path) -> str:
    """Return SHA-256 digest of a validated period_spec.yaml file."""
    _, digest = load_period_spec(path)
    return digest
