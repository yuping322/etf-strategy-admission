"""Lightweight verifier for dual-SHA256 ETF strategy admission passports."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import yaml

from ..core.io import ensure_relative_path, load_strict_json
from ..registry import RegisteredStrategy
from .passport import ETF_PASSPORT_SCHEMA
from .passport_hashing import (
    compute_logic_sha256,
    compute_weights_sha256,
    resolve_strategy_module_path,
)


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


def _nonempty_str(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def _resolve_weights_path_safe(
    w_path_raw: str,
    *,
    passport_path: Path,
    project_root: Path | None,
) -> Path:
    """Resolve weights_path safely without allowing traversal outside trusted bases."""
    wp = Path(w_path_raw)
    passport_dir = passport_path.parent.resolve()
    root_dir = project_root.resolve() if project_root is not None else passport_dir
    if wp.is_absolute():
        resolved = wp.resolve()
        if not (resolved.is_relative_to(root_dir) or resolved.is_relative_to(passport_dir)):
            raise ValueError(
                f"WEIGHTS_PATH_TRAVERSAL: {w_path_raw!r} escapes project_root and passport_dir"
            )
        return resolved
    # Relative path: verify against project_root first, then passport_dir.
    try:
        cand = ensure_relative_path(root_dir, wp)
        if cand.exists():
            return cand
    except ValueError:
        pass
    try:
        return ensure_relative_path(passport_dir, wp)
    except ValueError as exc:
        raise ValueError(
            f"WEIGHTS_PATH_TRAVERSAL: {w_path_raw!r} escapes project_root and passport_dir"
        ) from exc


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

    schema = _nonempty_str(raw.get("schema_version"))
    verdict = _nonempty_str(raw.get("verdict"))
    strategy_id = _nonempty_str(raw.get("strategy_id"))
    strategy_version = _nonempty_str(raw.get("strategy_version"))
    profile_id = _nonempty_str(raw.get("profile_id"))
    errs: list[str] = []

    if schema != ETF_PASSPORT_SCHEMA:
        errs.append(f"UNSUPPORTED_SCHEMA: {schema!r}")
    if verdict != "PASS":
        errs.append(f"VERDICT_NOT_PASS: verdict={verdict!r}")
    gate_summary_raw = raw.get("gate_summary")
    if isinstance(gate_summary_raw, dict) and "redteam" in gate_summary_raw:
        rt_block = gate_summary_raw.get("redteam")
        if not isinstance(rt_block, dict):
            errs.append("REDTEAM_BLOCK_INVALID")
        else:
            rt_status = _nonempty_str(rt_block.get("final_status"))
            if rt_status not in ("PASS", "CONDITIONAL_PASS"):
                errs.append(f"REDTEAM_VERDICT_NOT_PASS: final_status={rt_status!r}")
    if not strategy_id:
        errs.append("STRATEGY_ID_MISSING")
    elif expected_strategy_id and strategy_id != expected_strategy_id:
        errs.append(f"STRATEGY_ID_MISMATCH: expected {expected_strategy_id!r}, got {strategy_id!r}")
    if not profile_id:
        errs.append("PROFILE_ID_MISSING")
    elif expected_profile_id and profile_id != expected_profile_id:
        errs.append(f"PROFILE_ID_MISMATCH: expected {expected_profile_id!r}, got {profile_id!r}")

    issued_raw = raw.get("issued_at")
    if issued_raw is not None:
        issued_str = _nonempty_str(issued_raw)
        if not issued_str:
            errs.append(f"ISSUED_AT_INVALID: {issued_raw!r}")
        else:
            try:
                _parse_iso(issued_str)
            except ValueError:
                errs.append(f"ISSUED_AT_INVALID: {issued_raw!r}")

    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    exp_raw = _nonempty_str(raw.get("expires_at"))
    if not exp_raw:
        errs.append("EXPIRES_AT_MISSING")
    else:
        try:
            exp_dt = _parse_iso(exp_raw)
        except ValueError:
            errs.append(f"EXPIRES_AT_INVALID: {exp_raw!r}")
        else:
            if exp_dt < ref_now:
                errs.append(f"PASSPORT_EXPIRED: expired at {exp_raw}")

    expected_logic_sha = _nonempty_str(raw.get("logic_sha256"))
    if not expected_logic_sha:
        errs.append("LOGIC_SHA256_MISSING")
    elif verify_logic:
        if registered is None:
            errs.append("REGISTERED_STRATEGY_MISSING_FOR_LOGIC_CHECK")
        elif registered.strategy_id != strategy_id:
            errs.append(
                f"REGISTERED_STRATEGY_MISMATCH: expected {strategy_id!r}, "
                f"got {registered.strategy_id!r}"
            )
        elif strategy_version and registered.version != strategy_version:
            errs.append(
                f"REGISTERED_VERSION_MISMATCH: expected {strategy_version!r}, "
                f"got {registered.version!r}"
            )
        else:
            prof_path = registered.profile_path(profile_id)
            if prof_path is None or not prof_path.is_file():
                errs.append(f"PROFILE_NOT_FOUND_FOR_LOGIC_CHECK: {profile_id!r}")
            else:
                bundle_root = registered.bundle_root or registered.card_path.parent
                mod_path = resolve_strategy_module_path(
                    bundle_root,
                    registered.strategy_entrypoint,
                    card_path=registered.card_path,
                    project_root=project_root,
                )
                try:
                    actual_logic_sha = compute_logic_sha256(
                        module_path=mod_path,
                        card_path=registered.card_path,
                        profile_path=prof_path,
                        data_requirements_path=registered.data_requirements_path,
                        bundle_root=bundle_root,
                    )
                except (OSError, ValueError, SyntaxError, yaml.YAMLError) as exc:
                    errs.append(f"LOGIC_HASH_ERROR: {exc}")
                else:
                    if actual_logic_sha != expected_logic_sha:
                        errs.append(
                            f"LOGIC_TAMPERED: expected {expected_logic_sha[:12]}, "
                            f"got {actual_logic_sha[:12]}"
                        )

    expected_weights_sha = _nonempty_str(raw.get("weights_sha256"))
    w_path_raw = _nonempty_str(raw.get("weights_path"))
    if not expected_weights_sha or not w_path_raw:
        errs.append("WEIGHTS_DIGEST_OR_PATH_MISSING")
    elif verify_weights:
        try:
            wp = _resolve_weights_path_safe(
                w_path_raw,
                passport_path=p,
                project_root=project_root,
            )
        except ValueError as exc:
            errs.append(str(exc))
        else:
            if not wp.is_file():
                errs.append(f"WEIGHTS_FILE_MISSING: {wp}")
            else:
                try:
                    df = pd.read_parquet(wp)
                    if df.empty:
                        errs.append("WEIGHTS_EMPTY")
                    else:
                        actual_w_sha = compute_weights_sha256(df)
                        if actual_w_sha != expected_weights_sha:
                            errs.append(
                                f"WEIGHTS_TAMPERED: expected {expected_weights_sha[:12]}, "
                                f"got {actual_w_sha[:12]}"
                            )
                except Exception as exc:
                    errs.append(f"WEIGHTS_READ_OR_HASH_ERROR: {exc}")

    return PassportVerificationResult(
        valid=len(errs) == 0,
        schema_version=schema,
        verdict=verdict,
        strategy_id=strategy_id,
        profile_id=profile_id,
        errors=tuple(errs),
    )
