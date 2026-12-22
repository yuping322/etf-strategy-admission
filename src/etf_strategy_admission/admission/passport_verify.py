"""Lightweight verifier for dual-SHA256 ETF strategy admission passports."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from ..primitives import load_strict_json
from ..registry import RegisteredStrategy
from .hashing import (
    compute_logic_sha256,
    compute_weights_sha256,
    resolve_strategy_module_path,
)
from .passport import ETF_PASSPORT_SCHEMA


@dataclass(frozen=True)
class PassportVerificationResult:
    valid: bool
    schema_version: str
    verdict: str
    strategy_id: str
    profile_id: str
    errors: tuple[str, ...]


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def verify_etf_passport(
    passport_path: str | Path,
    *,
    project_root: Path | None = None,
    registered: RegisteredStrategy | None = None,
    expected_strategy_id: str | None = None,
    expected_profile_id: str | None = None,
    verify_logic: bool = True,
    verify_weights: bool = True,
    now: datetime | None = None,
) -> PassportVerificationResult:
    """Verify schema, PASS verdict, expiry, live logic_sha256, and frozen weights_sha256."""
    p = Path(passport_path)
    if not p.is_file():
        return PassportVerificationResult(
            valid=False,
            schema_version="",
            verdict="",
            strategy_id=expected_strategy_id or "",
            profile_id=expected_profile_id or "",
            errors=(f"PASSPORT_MISSING: {p}",),
        )
    try:
        raw = load_strict_json(p)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return PassportVerificationResult(
            valid=False,
            schema_version="",
            verdict="",
            strategy_id=expected_strategy_id or "",
            profile_id=expected_profile_id or "",
            errors=(f"PASSPORT_INVALID_JSON: {exc}",),
        )
    if not isinstance(raw, dict):
        return PassportVerificationResult(
            valid=False,
            schema_version="",
            verdict="",
            strategy_id=expected_strategy_id or "",
            profile_id=expected_profile_id or "",
            errors=("PASSPORT_NOT_OBJECT",),
        )

    schema = str(raw.get("schema_version", ""))
    verdict = str(raw.get("verdict", ""))
    strategy_id = str(raw.get("strategy_id", ""))
    profile_id = str(raw.get("profile_id", ""))
    errs: list[str] = []

    if schema != ETF_PASSPORT_SCHEMA:
        errs.append(f"UNSUPPORTED_SCHEMA: {schema!r}")
    if verdict != "PASS":
        errs.append(f"VERDICT_NOT_PASS: verdict={verdict!r}")
    if expected_strategy_id and strategy_id != expected_strategy_id:
        errs.append(f"STRATEGY_ID_MISMATCH: expected {expected_strategy_id!r}, got {strategy_id!r}")
    if expected_profile_id and profile_id != expected_profile_id:
        errs.append(f"PROFILE_ID_MISMATCH: expected {expected_profile_id!r}, got {profile_id!r}")

    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    exp_raw = raw.get("expires_at")
    if not exp_raw:
        errs.append("EXPIRES_AT_MISSING")
    else:
        try:
            exp_dt = _parse_iso(str(exp_raw))
        except ValueError:
            errs.append(f"EXPIRES_AT_INVALID: {exp_raw!r}")
        else:
            if exp_dt < ref_now:
                errs.append(f"PASSPORT_EXPIRED: expired at {exp_raw}")

    expected_logic_sha = str(raw.get("logic_sha256", ""))
    if not expected_logic_sha:
        errs.append("LOGIC_SHA256_MISSING")
    elif verify_logic and registered is not None:
        prof_path = registered.profile_path(profile_id)
        if prof_path is None or not prof_path.is_file():
            errs.append(f"PROFILE_NOT_FOUND_FOR_LOGIC_CHECK: {profile_id!r}")
        else:
            mod_path = resolve_strategy_module_path(
                registered.bundle_root or registered.card_path.parent,
                registered.strategy_entrypoint,
            )
            actual_logic_sha = compute_logic_sha256(
                module_path=mod_path,
                card_path=registered.card_path,
                profile_path=prof_path,
                data_requirements_path=registered.data_requirements_path,
            )
            if actual_logic_sha != expected_logic_sha:
                errs.append(
                    f"LOGIC_TAMPERED: expected {expected_logic_sha[:12]}, "
                    f"got {actual_logic_sha[:12]}"
                )

    expected_weights_sha = str(raw.get("weights_sha256", ""))
    w_path_raw = str(raw.get("weights_path", ""))
    if not expected_weights_sha or not w_path_raw:
        errs.append("WEIGHTS_DIGEST_OR_PATH_MISSING")
    elif verify_weights:
        wp = Path(w_path_raw)
        if not wp.is_absolute():
            base = project_root.resolve() if project_root is not None else p.parent.resolve()
            candidate = (base / wp).resolve()
            if not candidate.exists():
                candidate = (p.parent / wp).resolve()
            wp = candidate
        if not wp.is_file():
            errs.append(f"WEIGHTS_FILE_MISSING: {wp}")
        else:
            df = pd.read_parquet(wp)
            actual_w_sha = compute_weights_sha256(df)
            if actual_w_sha != expected_weights_sha:
                errs.append(
                    f"WEIGHTS_TAMPERED: expected {expected_weights_sha[:12]}, "
                    f"got {actual_w_sha[:12]}"
                )

    return PassportVerificationResult(
        valid=len(errs) == 0,
        schema_version=schema,
        verdict=verdict,
        strategy_id=strategy_id,
        profile_id=profile_id,
        errors=tuple(errs),
    )
