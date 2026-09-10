"""Deterministic comparison of externally exported source signals and intents.

The checker is deliberately evidence-producing rather than approval-producing.
It can prove that two exported signal files match within declared tolerances,
but a human still has to review timing, source semantics and lockbox evidence
before changing a Card's ``equivalence_status``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pandas as pd

SCHEMA_VERSION = "etf_strategy_equivalence/1.0"


def compare_signal_frames(
    expected: pd.DataFrame,
    actual: pd.DataFrame,
    *,
    strategy_id: str,
    strategy_version: str,
    source_evidence_id: str,
    min_precision: float = 0.99,
    min_recall: float = 0.99,
    max_weight_mae: float = 1e-8,
) -> dict[str, Any]:
    """Compare date/ETF signal keys and optional weights.

    Accepted date columns are ``trade_date``, ``as_of_date`` or ``date``;
    accepted symbol columns are ``security_code`` or ``symbol``.  A source
    export may omit weights, in which case key equivalence is still measured
    and the weight metric is reported as not applicable.
    """
    if not 0 <= min_precision <= 1 or not 0 <= min_recall <= 1:
        raise ValueError("precision and recall thresholds must be in [0, 1]")
    if max_weight_mae < 0:
        raise ValueError("max_weight_mae must be non-negative")
    expected_norm = _normalize(expected, "expected")
    actual_norm = _normalize(actual, "actual")
    expected_keys = set(
        zip(expected_norm["trade_date"], expected_norm["security_code"], strict=True)
    )
    actual_keys = set(zip(actual_norm["trade_date"], actual_norm["security_code"], strict=True))
    intersection = expected_keys & actual_keys
    precision = len(intersection) / len(actual_keys) if actual_keys else 0.0
    recall = len(intersection) / len(expected_keys) if expected_keys else 0.0
    union = expected_keys | actual_keys
    jaccard = len(intersection) / len(union) if union else 1.0
    weights = _weight_metrics(expected_norm, actual_norm, intersection)
    weight_status = weights["weight_status"]
    status = (
        "PASS"
        if precision >= min_precision
        and recall >= min_recall
        and weight_status in {"PASS", "NOT_APPLICABLE"}
        and float(weights.get("weight_mae", 0.0)) <= max_weight_mae
        else "BLOCK"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "source_evidence_id": source_evidence_id,
        "status": status,
        "equivalence_status": "candidate" if status == "PASS" else "rejected",
        "human_review_required": True,
        "expected_sha256": _frame_hash(expected_norm),
        "actual_sha256": _frame_hash(actual_norm),
        "expected_signal_count": len(expected_keys),
        "actual_signal_count": len(actual_keys),
        "intersection_count": len(intersection),
        "missing_signal_count": len(expected_keys - actual_keys),
        "extra_signal_count": len(actual_keys - expected_keys),
        "precision": precision,
        "recall": recall,
        "jaccard": jaccard,
        "thresholds": {
            "min_precision": min_precision,
            "min_recall": min_recall,
            "max_weight_mae": max_weight_mae,
        },
        **weights,
    }


def write_equivalence_report(report: dict[str, Any], output: str | Path) -> Path:
    """Write one immutable JSON-compatible comparison report."""
    destination = Path(output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if destination.exists():
        existing = json.loads(destination.read_text(encoding="utf-8"))
        if existing != report:
            raise ValueError(
                f"equivalence report already exists with different content: {destination}"
            )
        return destination
    temporary = destination.with_name(f".{destination.name}.writing")
    temporary.write_text(payload, encoding="utf-8")
    if destination.exists():
        temporary.unlink(missing_ok=True)
        raise FileExistsError(f"equivalence report was created concurrently: {destination}")
    os.replace(temporary, destination)
    return destination


def verify_equivalence_claim(
    report_path: str | Path,
    *,
    strategy_id: str,
    strategy_version: str,
    source_evidence_id: str,
) -> dict[str, Any]:
    """Verify the immutable report referenced by a ``verified`` Card claim."""
    path = Path(report_path)
    if not path.exists():
        raise FileNotFoundError(f"equivalence report not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    required = {
        "schema_version": SCHEMA_VERSION,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "source_evidence_id": source_evidence_id,
        "status": "PASS",
    }
    mismatches = [key for key, expected in required.items() if raw.get(key) != expected]
    if mismatches:
        raise ValueError(f"equivalence report claim mismatch for {path}: {','.join(mismatches)}")
    if raw.get("human_review_required") is not True:
        raise ValueError(f"equivalence report must retain human review marker: {path}")
    return {
        "status": "PASS",
        "report_path": str(path),
        "report_sha256": _path_hash(path),
    }


def _normalize(frame: pd.DataFrame, label: str) -> pd.DataFrame:
    if not isinstance(frame, pd.DataFrame):
        raise TypeError(f"{label} signal export must be a DataFrame")
    date_column = next(
        (column for column in ("trade_date", "as_of_date", "date") if column in frame), None
    )
    symbol_column = next(
        (column for column in ("security_code", "symbol") if column in frame), None
    )
    if date_column is None or symbol_column is None:
        raise ValueError(f"{label} signal export must contain a date and symbol column")
    result = frame.copy()
    result["trade_date"] = pd.to_datetime(result[date_column], errors="coerce").dt.strftime(
        "%Y-%m-%d"
    )
    result["security_code"] = result[symbol_column].astype(str)
    result = result.dropna(subset=["trade_date"])
    if result.duplicated(["trade_date", "security_code"]).any():
        raise ValueError(f"{label} signal export contains duplicate date/security keys")
    columns = ["trade_date", "security_code"]
    weight_column = next(
        (column for column in ("target_weight", "weight", "signal_weight") if column in result),
        None,
    )
    if weight_column is not None:
        result["target_weight"] = pd.to_numeric(result[weight_column], errors="coerce")
        if result["target_weight"].isna().any():
            raise ValueError(f"{label} signal export contains invalid weights")
        columns.append("target_weight")
    return result[columns].sort_values(["trade_date", "security_code"]).reset_index(drop=True)


def _weight_metrics(
    expected: pd.DataFrame,
    actual: pd.DataFrame,
    intersection: set[tuple[str, str]],
) -> dict[str, Any]:
    if "target_weight" not in expected or "target_weight" not in actual:
        return {"weight_status": "NOT_APPLICABLE", "weight_mae": 0.0}
    if not intersection:
        return {"weight_status": "BLOCK", "weight_mae": float("inf")}
    left = expected.set_index(["trade_date", "security_code"])["target_weight"]
    right = actual.set_index(["trade_date", "security_code"])["target_weight"]
    keys = sorted(intersection)
    difference = left.loc[keys].to_numpy() - right.loc[keys].to_numpy()
    mae = float(abs(difference).mean())
    return {"weight_status": "PASS", "weight_mae": mae}


def _frame_hash(frame: pd.DataFrame) -> str:
    ordered = frame.sort_index(axis=1).sort_values(list(frame.columns)).reset_index(drop=True)
    digest = pd.util.hash_pandas_object(ordered, index=True).to_numpy().tobytes()
    return hashlib.sha256(digest).hexdigest()


def _path_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


__all__ = [
    "SCHEMA_VERSION",
    "compare_signal_frames",
    "verify_equivalence_claim",
    "write_equivalence_report",
]
