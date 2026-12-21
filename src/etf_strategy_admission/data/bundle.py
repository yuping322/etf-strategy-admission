"""Immutable manifest creation and verification for external ETF bundles.

The data machine may download and normalize as much history as it needs.  The
admission machine receives only this directory plus a manifest and verifies
the exact table bytes/shape before running any strategy.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from ..primitives import atomic_write_text, canonical_frame_sha256, ensure_relative_path
from .contracts import (
    validate_corporate_actions,
    validate_instrument_master,
    validate_price_panel,
)

SCHEMA_VERSION = "etf_data_bundle_manifest/1.0"
DATASET_READINESS_POLICY = "core_forward_optional_review_lag/v1"
PRICE_BASIS_VALUES = frozenset({"qfq_legacy", "raw_with_adj_factor"})
CORE_TABLES = ("instrument_master", "etf_market_daily")
OPTIONAL_TABLES = (
    "nav_iopv",
    "benchmark_returns",
    "tracking_benchmark_returns",
    "underlying_calendar",
    "index_market_daily",
    "etf_market_intraday",
    "regime_daily",
    "industry_membership",
    "cross_border_calendar",
    "corporate_actions",
    "macro_bond_yield",
    "index_valuation",
    "macro_fx_usdcny",
    "etf_share_flow",
    "etf_nav_premium",
    "etf_option_iv_surface",
)


def write_bundle_manifest(
    root: str | Path,
    *,
    output: str | Path | None = None,
    source_provider: str = "external",
    source_version: str = "",
    bundle_id: str | None = None,
    exporter_release: str = "",
    exporter_sha256: str = "",
    dataset_schemas: dict[str, str] | None = None,
    adjustment_policy: str = "",
    known_at_policy: str = "",
    pit_policy: str = "",
    dataset_readiness: dict[str, Any] | None = None,
    price_basis: str = "",
    benchmark_id: str = "",
) -> Path:
    bundle_root = Path(root)
    payload = build_bundle_manifest(
        bundle_root,
        source_provider=source_provider,
        source_version=source_version,
        bundle_id=bundle_id,
        exporter_release=exporter_release,
        exporter_sha256=exporter_sha256,
        dataset_schemas=dataset_schemas,
        adjustment_policy=adjustment_policy,
        known_at_policy=known_at_policy,
        pit_policy=pit_policy,
        dataset_readiness=dataset_readiness,
        price_basis=price_basis,
        benchmark_id=benchmark_id,
    )
    destination = Path(output) if output is not None else bundle_root / "bundle_manifest.yaml"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        receipt = verify_bundle_manifest(bundle_root, destination)
        if receipt["status"] == "PASS":
            return destination
        raise ValueError(
            f"existing ETF bundle manifest is not valid and cannot be overwritten: {destination}"
        )
    atomic_write_text(destination, yaml.safe_dump(payload, sort_keys=False))
    return destination


def build_bundle_manifest(
    root: Path,
    *,
    source_provider: str = "external",
    source_version: str = "",
    bundle_id: str | None = None,
    exporter_release: str = "",
    exporter_sha256: str = "",
    dataset_schemas: dict[str, str] | None = None,
    adjustment_policy: str = "",
    known_at_policy: str = "",
    pit_policy: str = "",
    dataset_readiness: dict[str, Any] | None = None,
    price_basis: str = "",
    benchmark_id: str = "",
) -> dict[str, Any]:
    tables: list[dict[str, Any]] = []
    for stem in (*CORE_TABLES, *OPTIONAL_TABLES):
        path = _resolve_table(root, stem)
        if path is None:
            if stem in CORE_TABLES:
                raise FileNotFoundError(f"required ETF bundle table is missing: {stem}")
            continue
        frame = _read_table(path, root=root)
        if stem == "instrument_master":
            validate_instrument_master(frame)
        elif stem == "etf_market_daily":
            validate_price_panel(frame)
        elif stem == "corporate_actions":
            validate_corporate_actions(frame)
        tables.append(_table_entry(root, stem, path, frame))
    if bundle_id is None:
        bundle_id = f"etf_bundle_{_manifest_digest(tables)[:12]}"
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "bundle_id": bundle_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_provider": source_provider,
        "source_version": source_version,
        "tables": tables,
    }
    optional_metadata = {
        "exporter_release": exporter_release,
        "exporter_sha256": exporter_sha256,
        "dataset_schemas": dataset_schemas or {},
        "adjustment_policy": adjustment_policy,
        "known_at_policy": known_at_policy,
        "pit_policy": pit_policy,
        "dataset_readiness": dataset_readiness or {},
        "price_basis": price_basis,
        "benchmark_id": benchmark_id,
    }
    payload.update({key: value for key, value in optional_metadata.items() if value})
    return payload


def verify_bundle_manifest(
    root: str | Path,
    manifest: str | Path | None = None,
    *,
    required_tables: tuple[str, ...] = CORE_TABLES,
) -> dict[str, Any]:
    bundle_root = Path(root)
    manifest_path = Path(manifest) if manifest is not None else bundle_root / "bundle_manifest.yaml"
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    issues: list[str] = []
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        issues.append("unsupported_bundle_manifest_schema")
        raw = raw if isinstance(raw, dict) else {}

    raw_tables = raw.get("tables", [])
    entries: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_tables, list):
        issues.append("manifest_tables_invalid")
    else:
        for idx, item in enumerate(raw_tables):
            if not isinstance(item, dict):
                issues.append(f"manifest_table_entry_invalid:{idx}")
                continue
            logical_name = item.get("logical_name")
            if not isinstance(logical_name, str) or not logical_name.strip():
                issues.append(f"manifest_table_missing_logical_name:{idx}")
                continue
            if logical_name in entries:
                issues.append(f"manifest_table_duplicate_logical_name:{logical_name}")
                continue
            entries[logical_name] = item

    checked: list[dict[str, Any]] = []
    for logical_name in required_tables:
        if logical_name not in entries:
            issues.append(f"manifest_missing_table:{logical_name}")
    for logical_name, expected in sorted(entries.items()):
        path = _resolve_table(bundle_root, logical_name)
        if path is None:
            issues.append(f"table_missing:{logical_name}")
            continue
        try:
            frame = _read_table(path, root=bundle_root)
            actual = _table_entry(bundle_root, logical_name, path, frame)
        except ValueError as exc:
            if str(exc).startswith("bundle_symlink_escape:"):
                issue = str(exc)
                if issue not in issues:
                    issues.append(issue)
                checked.append({"logical_name": logical_name, "status": "BLOCK"})
                continue
            raise
        mismatches = [
            key
            for key in ("relative_path", "row_count", "file_sha256")
            if actual.get(key) != expected.get(key)
        ]
        if "columns" in expected:
            if not isinstance(expected["columns"], list):
                mismatches.append("columns")
            else:
                expected_cols = [str(col) for col in expected["columns"]]
                if actual.get("columns") != expected_cols:
                    mismatches.append("columns")
        for date_key in ("date_min", "date_max"):
            if date_key not in expected:
                continue
            expected_date = expected[date_key]
            actual_date = actual.get(date_key)
            if expected_date is None:
                if actual_date is not None:
                    mismatches.append(date_key)
            elif actual_date is None:
                mismatches.append(date_key)
            else:
                try:
                    exp_ts = pd.Timestamp(expected_date)
                    act_ts = pd.Timestamp(actual_date)
                    if pd.isna(exp_ts) or pd.isna(act_ts) or act_ts != exp_ts:
                        mismatches.append(date_key)
                except (TypeError, ValueError):
                    if str(actual_date) != str(expected_date):
                        mismatches.append(date_key)
        expected_frame = expected.get("frame_sha256")
        # Accept canonical or pre-v2.1.1 legacy digests. When the on-disk bytes
        # already match file_sha256, skip a frame digest mismatch caused by
        # pandas 2.x vs 3.x hash_pandas_object differences.
        accepted_frames = {actual.get("frame_sha256"), _legacy_frame_sha256(frame)}
        file_ok = actual.get("file_sha256") == expected.get("file_sha256")
        row_ok = actual.get("row_count") == expected.get("row_count")
        if expected_frame not in accepted_frames and not (file_ok and row_ok):
            mismatches.append("frame_sha256")
        if mismatches:
            issues.append(f"table_mismatch:{logical_name}:{','.join(mismatches)}")
        checked.append(
            {"logical_name": logical_name, "status": "PASS" if not mismatches else "BLOCK"}
        )
    base_resolved = bundle_root.resolve()
    if bundle_root.is_dir():
        for child in sorted(bundle_root.rglob("*")):
            if child.is_symlink():
                issue = f"bundle_symlink_escape:{child.relative_to(bundle_root)}"
                try:
                    resolved = child.resolve()
                except OSError:
                    if issue not in issues:
                        issues.append(issue)
                    continue
                if not resolved.is_relative_to(base_resolved):
                    if issue not in issues:
                        issues.append(issue)
    issues.extend(_verify_dataset_readiness(bundle_root, raw, entries))
    issues.extend(_verify_price_basis(bundle_root, raw, entries))
    return {
        "schema_version": raw.get("schema_version"),
        "bundle_id": raw.get("bundle_id", ""),
        "source_provider": raw.get("source_provider", ""),
        "source_version": raw.get("source_version", ""),
        "dataset_readiness": raw.get("dataset_readiness", {}),
        "price_basis": raw.get("price_basis", ""),
        "table_count": len(checked),
        "checked": checked,
        "status": "PASS" if not issues else "BLOCK",
        "issues": issues,
    }


def _verify_dataset_readiness(
    root: Path,
    manifest: dict[str, Any],
    entries: dict[str, dict[str, Any]],
) -> list[str]:
    """Validate optional readiness evidence without breaking legacy manifests."""
    readiness = manifest.get("dataset_readiness")
    if readiness in (None, {}):
        return []
    if not isinstance(readiness, dict):
        return ["dataset_readiness_invalid"]
    if readiness.get("policy_version") != DATASET_READINESS_POLICY:
        return ["dataset_readiness_policy_unsupported"]

    issues: list[str] = []
    try:
        target = pd.Timestamp(str(readiness["target_session"])).normalize()
    except (KeyError, TypeError, ValueError):
        return ["dataset_readiness_target_session_invalid"]
    try:
        captured_at = pd.Timestamp(str(readiness["captured_at"]))
        if captured_at.tzinfo is None:
            issues.append("dataset_readiness_captured_at_timezone_missing")
    except (KeyError, TypeError, ValueError):
        issues.append("dataset_readiness_captured_at_invalid")

    datasets = readiness.get("datasets")
    if not isinstance(datasets, dict):
        return [*issues, "dataset_readiness_datasets_invalid"]
    for required in ("etf_market_daily", "nav_iopv"):
        if required not in datasets:
            issues.append(f"dataset_readiness_missing:{required}")

    try:
        active_codes = _active_security_codes(root, target)
    except ValueError as exc:
        if str(exc).startswith("bundle_symlink_escape:"):
            issues.append(str(exc))
            return issues
        raise
    for logical_name, evidence in sorted(datasets.items()):
        if logical_name not in entries:
            issues.append(f"dataset_readiness_table_missing:{logical_name}")
            continue
        if not isinstance(evidence, dict):
            issues.append(f"dataset_readiness_entry_invalid:{logical_name}")
            continue
        role = evidence.get("role")
        expected_role = "core_forward" if logical_name == "etf_market_daily" else "optional_review"
        if role != expected_role:
            issues.append(f"dataset_readiness_role_invalid:{logical_name}")
        entity_key = evidence.get("entity_key")
        if entity_key is not None and not isinstance(entity_key, str):
            issues.append(f"dataset_readiness_entity_key_invalid:{logical_name}")
            continue
        expected_entities = evidence.get("expected_entities")
        if (
            not isinstance(expected_entities, list)
            or not expected_entities
            or len({str(value) for value in expected_entities}) != len(expected_entities)
        ):
            issues.append(f"dataset_readiness_expected_entities_invalid:{logical_name}")
            continue
        expected_values = sorted(str(value) for value in expected_entities)
        if logical_name in {"etf_market_daily", "nav_iopv"} and expected_values != active_codes:
            issues.append(f"dataset_readiness_universe_mismatch:{logical_name}")

        raw_rel = entries[logical_name].get("relative_path")
        if not isinstance(raw_rel, str) or not raw_rel.strip():
            issues.append(f"dataset_readiness_invalid_relative_path:{logical_name}")
            continue
        try:
            table_path = ensure_relative_path(root, raw_rel)
        except ValueError:
            issues.append(f"dataset_readiness_path_traversal:{logical_name}")
            continue
        resolved_table = _resolve_table(root, logical_name)
        if resolved_table is None or table_path != resolved_table.resolve():
            issues.append(f"dataset_readiness_relative_path_mismatch:{logical_name}")
            continue

        try:
            frame = _read_table(table_path, root=root)
        except ValueError as exc:
            if str(exc).startswith("bundle_symlink_escape:"):
                issues.append(str(exc))
                continue
            raise
        actual_latest = _latest_dates_by_entity(frame, entity_key, expected_values)
        declared_latest = evidence.get("latest_date_by_entity")
        if declared_latest != actual_latest:
            issues.append(f"dataset_readiness_latest_mismatch:{logical_name}")
        if "trade_date" in frame.columns:
            dates = pd.to_datetime(frame["trade_date"], errors="coerce")
            if dates.isna().any() or (dates > target).any():
                issues.append(f"dataset_readiness_future_or_invalid_date:{logical_name}")
        target_text = target.date().isoformat()
        missing = sorted(
            entity for entity, latest in actual_latest.items() if latest != target_text
        )
        if evidence.get("missing_entities") != missing:
            issues.append(f"dataset_readiness_missing_entities_mismatch:{logical_name}")
        fetch_errors = evidence.get("fetch_errors", {})
        if not isinstance(fetch_errors, dict) or not set(map(str, fetch_errors)).issubset(
            set(expected_values)
        ):
            issues.append(f"dataset_readiness_fetch_errors_invalid:{logical_name}")
            fetch_errors = {}
        expected_status = "READY" if not missing and not fetch_errors else "LATE"
        if evidence.get("status") != expected_status:
            issues.append(f"dataset_readiness_status_mismatch:{logical_name}")
        if logical_name == "etf_market_daily" and expected_status != "READY":
            issues.append("dataset_readiness_core_not_ready:etf_market_daily")
    return issues


def _active_security_codes(root: Path, target: pd.Timestamp) -> list[str]:
    path = _resolve_table(root, "instrument_master")
    if path is None:
        return []
    frame = _read_table(path, root=root)
    listing = pd.to_datetime(frame["listing_date"], errors="coerce")
    if "delisting_date" in frame.columns:
        delisting = pd.to_datetime(frame["delisting_date"], errors="coerce")
    else:
        delisting = pd.Series(pd.NaT, index=frame.index)
    active = listing.le(target) & (delisting.isna() | delisting.ge(target))
    return sorted(frame.loc[active, "security_code"].astype(str).tolist())


def _latest_dates_by_entity(
    frame: pd.DataFrame,
    entity_key: str | None,
    expected_entities: list[str],
) -> dict[str, str | None]:
    if "trade_date" not in frame.columns:
        return {entity: None for entity in expected_entities}
    dates = pd.to_datetime(frame["trade_date"], errors="coerce")
    if entity_key is None:
        latest = dates.max()
        value = None if pd.isna(latest) else pd.Timestamp(latest).date().isoformat()
        return {entity: value for entity in expected_entities}
    if entity_key not in frame.columns:
        return {entity: None for entity in expected_entities}
    values: dict[str, str | None] = {}
    entities = frame[entity_key].astype(str)
    for entity in expected_entities:
        latest = dates.loc[entities.eq(entity)].max()
        values[entity] = None if pd.isna(latest) else pd.Timestamp(latest).date().isoformat()
    return values


def _table_entry(root: Path, logical_name: str, path: Path, frame: pd.DataFrame) -> dict[str, Any]:
    return {
        "logical_name": logical_name,
        "relative_path": str(path.relative_to(root)),
        "row_count": int(len(frame)),
        "columns": [str(column) for column in frame.columns],
        "file_sha256": _path_sha256(path, root=root),
        "frame_sha256": _frame_sha256(frame),
        "date_min": _date_bound(frame, minimum=True),
        "date_max": _date_bound(frame, minimum=False),
    }


def _resolve_table(root: Path, stem: str) -> Path | None:
    if not stem or "/" in stem or "\\" in stem or stem in {".", ".."}:
        return None
    direct = root / stem
    candidates = (direct, root / f"{stem}.parquet", root / f"{stem}.csv")
    for candidate in candidates:
        if candidate.exists():
            try:
                ensure_relative_path(root, candidate)
            except ValueError:
                return None
            return candidate
    return None


def _assert_no_symlink_escape(path: Path, *, root: Path | None = None) -> None:
    anchor = root if root is not None else path
    base_resolved = anchor.resolve()
    targets = [path]
    if path.is_dir():
        targets.extend(sorted(path.rglob("*")))
    for candidate in targets:
        try:
            rel: Path | str = candidate.relative_to(anchor)
        except ValueError:
            rel = candidate.name
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise ValueError(f"bundle_symlink_escape:{rel}") from exc
        if not resolved.is_relative_to(base_resolved):
            raise ValueError(f"bundle_symlink_escape:{rel}")


def _read_table(path: Path, *, root: Path | None = None) -> pd.DataFrame:
    if path.is_dir() or root is not None:
        _assert_no_symlink_escape(path, root=root)
    if path.is_dir():
        return pd.read_parquet(path)
    if path.suffix == ".parquet":
        return pd.read_parquet(path)
    if path.suffix == ".csv":
        return pd.read_csv(path)
    raise ValueError(f"unsupported ETF bundle table format: {path}")


def _date_bound(frame: pd.DataFrame, *, minimum: bool) -> str | None:
    if "trade_date" not in frame.columns or frame.empty:
        return None
    values = pd.to_datetime(frame["trade_date"], errors="coerce").dropna()
    if values.empty:
        return None
    return str(values.min() if minimum else values.max())


def _path_sha256(path: Path, *, root: Path | None = None) -> str:
    if path.is_dir() or root is not None:
        _assert_no_symlink_escape(path, root=root)
    digest = hashlib.sha256()
    if path.is_dir():
        for child in sorted(item for item in path.rglob("*") if item.is_file()):
            digest.update(str(child.relative_to(path)).encode("utf-8"))
            digest.update(child.read_bytes())
    else:
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _frame_sha256(frame: pd.DataFrame) -> str:
    return canonical_frame_sha256(frame)


def _legacy_frame_sha256(frame: pd.DataFrame) -> str:
    """Accept paper-state manifests written before canonical_frame_sha256.

    Pre-v2.1.1 GHA runners hashed frames by stringifying *date columns then
    ``hash_pandas_object``. Existing ``paper-state/*`` bundles still carry those
    digests, so verify must accept either algorithm while new writes keep the
    canonical digest.
    """
    current = frame.copy()
    for column in current.columns:
        if str(column).endswith("date") or column == "trade_date":
            current[column] = current[column].astype(str)
    if current.empty:
        return hashlib.sha256(b"").hexdigest()
    current = current.sort_index(axis=1).sort_values(list(current.columns)).reset_index(drop=True)
    return hashlib.sha256(
        pd.util.hash_pandas_object(current, index=True).to_numpy(dtype=np.uint64).tobytes()
    ).hexdigest()


def _manifest_digest(tables: list[dict[str, Any]]) -> str:
    payload = json.dumps(tables, sort_keys=True, ensure_ascii=False, default=str, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _verify_price_basis(
    root: Path,
    manifest: dict[str, Any],
    entries: dict[str, dict[str, Any]],
) -> list[str]:
    """Verify price_basis contract and prevent dividend double-counting (WP2).

    When ``price_basis`` is omitted or empty, default fail-closed to
    ``qfq_legacy`` so non-empty ``corporate_actions`` is always blocked.
    """
    raw_basis = str(manifest.get("price_basis", "") or "").strip()
    basis = raw_basis if raw_basis else "qfq_legacy"
    if basis not in PRICE_BASIS_VALUES:
        return [f"unsupported_price_basis:{basis}"]
    issues: list[str] = []
    if basis == "qfq_legacy" and "corporate_actions" in entries:
        ca_entry = entries["corporate_actions"]
        if int(ca_entry.get("row_count", 0) or 0) > 0:
            issues.append("qfq_legacy_conflicts_with_corporate_actions")
    elif basis == "raw_with_adj_factor" and "etf_market_daily" in entries:
        rel = entries["etf_market_daily"].get("relative_path")
        if isinstance(rel, str) and rel.strip():
            try:
                market_path = ensure_relative_path(root, rel)
            except ValueError:
                issues.append("raw_with_adj_factor_path_traversal")
                return issues
            try:
                market = _read_table(market_path, root=root)
            except ValueError as exc:
                if str(exc).startswith("bundle_symlink_escape:"):
                    issues.append(str(exc))
                    return issues
                raise
            if "adj_factor" not in market.columns:
                issues.append("raw_with_adj_factor_missing_adj_factor_column")
            else:
                factors = pd.to_numeric(market["adj_factor"], errors="coerce")
                arr = factors.to_numpy(dtype=float, na_value=float("nan"))
                if not np.isfinite(arr).all() or (arr <= 0).any():
                    issues.append("raw_with_adj_factor_invalid_adj_factor")
                else:
                    ca_frame: pd.DataFrame | None = None
                    if "corporate_actions" in entries:
                        ca_rel = entries["corporate_actions"].get("relative_path")
                        if isinstance(ca_rel, str) and ca_rel.strip():
                            try:
                                ca_path = ensure_relative_path(root, ca_rel)
                            except ValueError:
                                issues.append("raw_with_adj_factor_ca_path_traversal")
                                return issues
                            if ca_path.exists():
                                try:
                                    ca_frame = _read_table(ca_path, root=root)
                                except ValueError as exc:
                                    if str(exc).startswith("bundle_symlink_escape:"):
                                        issues.append(str(exc))
                                        return issues
                                    raise
                    issues.extend(_verify_corporate_action_integrity(market, ca_frame))
    return issues


def _verify_corporate_action_integrity(
    market: pd.DataFrame,
    corporate_actions: pd.DataFrame | None,
) -> list[str]:
    """Guard against 10x dividend unit errors, false dividends, and unadjusted splits."""
    issues: list[str] = []
    if market.empty or not {"security_code", "trade_date", "close", "adj_factor"}.issubset(
        market.columns
    ):
        return issues

    ordered = market.copy()
    ordered["trade_date"] = pd.to_datetime(ordered["trade_date"], errors="coerce").dt.normalize()
    ordered["close"] = pd.to_numeric(ordered["close"], errors="coerce")
    ordered["adj_factor"] = pd.to_numeric(ordered["adj_factor"], errors="coerce")
    has_open = "open" in ordered.columns
    if has_open:
        ordered["open"] = pd.to_numeric(ordered["open"], errors="coerce")
    ordered = (
        ordered.loc[ordered["trade_date"].notna()]
        .sort_values(["security_code", "trade_date"], kind="mergesort")
        .drop_duplicates(subset=["security_code", "trade_date"], keep="last")
        .reset_index(drop=True)
    )

    # 1. Unadjusted split cliff guard (single-day raw & adj drop > 50% with flat adj_factor)
    for code, grp in ordered.groupby("security_code", sort=False):
        closes = grp["close"].to_numpy()
        factors = grp["adj_factor"].to_numpy()
        dates = grp["trade_date"].to_list()
        for i in range(1, len(dates)):
            prev_c, curr_c = closes[i - 1], closes[i]
            prev_f, curr_f = factors[i - 1], factors[i]
            if (
                np.isfinite(prev_c)
                and np.isfinite(curr_c)
                and np.isfinite(prev_f)
                and np.isfinite(curr_f)
                and prev_c > 0
                and curr_c > 0
                and prev_f > 0
                and curr_f > 0
            ):
                raw_ret = curr_c / prev_c - 1.0
                adj_ret = (curr_c * curr_f) / (prev_c * prev_f) - 1.0
                if raw_ret < -0.50 and adj_ret < -0.50 and abs(curr_f / prev_f - 1.0) < 0.01:
                    issues.append(
                        f"etf_market_daily_unadjusted_split_cliff:{code}:{dates[i].date().isoformat()}"
                    )

    if corporate_actions is None or corporate_actions.empty:
        return issues
    if not {"security_code", "ex_date", "action_type"}.issubset(corporate_actions.columns):
        return issues

    ca = corporate_actions.copy()
    ca["ex_date"] = pd.to_datetime(ca["ex_date"], errors="coerce").dt.normalize()
    sec_norm = ca["security_code"].astype(str).str.strip()
    type_norm = ca["action_type"].astype(str).str.strip().str.lower()
    dup_keys = pd.DataFrame(
        {"security_code": sec_norm, "ex_date": ca["ex_date"], "action_type": type_norm}
    )
    dup_mask = dup_keys.duplicated(keep=False)
    if dup_mask.any():
        seen_dups: set[tuple[str, str, str]] = set()
        for sec, ex_dt, atype in zip(
            sec_norm.loc[dup_mask],
            ca.loc[dup_mask, "ex_date"],
            type_norm.loc[dup_mask],
            strict=True,
        ):
            dt_str = pd.Timestamp(ex_dt).date().isoformat() if pd.notna(ex_dt) else "NaT"
            key = (str(sec), dt_str, str(atype))
            if key not in seen_dups:
                seen_dups.add(key)
                issues.append(f"corporate_action_duplicate_key:{sec}:{dt_str}:{atype}")

    if "cash_per_share" not in ca.columns:
        return issues
    ca["cash_per_share"] = pd.to_numeric(ca["cash_per_share"], errors="coerce").fillna(0.0)
    ca_div = ca.loc[type_norm.eq("cash_dividend")]
    if ca_div.empty:
        return issues

    # Build fast lookup per security_code
    mkt_by_code: dict[str, pd.DataFrame] = {
        str(code): grp.reset_index(drop=True)
        for code, grp in ordered.groupby("security_code", sort=False)
    }
    false_pos_counts: dict[str, int] = {}
    for r in ca_div.itertuples(index=False):
        code = str(r.security_code)
        ex_dt = pd.Timestamp(r.ex_date)
        cash = float(r.cash_per_share)
        grp = mkt_by_code.get(code)
        if grp is None or cash <= 0.0:
            continue
        matches = grp.index[grp["trade_date"].eq(ex_dt)]
        if len(matches) == 0 or int(matches[0]) == 0:
            continue
        i = int(matches[0])
        prev_c = float(grp.at[i - 1, "close"])
        curr_c = float(grp.at[i, "close"])
        if prev_c <= 0 or curr_c <= 0:
            continue
        div_yield = cash / prev_c
        raw_ret = curr_c / prev_c - 1.0
        # 2. 10x / oversized dividend unit mismatch guard
        if div_yield > 0.25 or (
            div_yield > 0.045
            and abs(raw_ret + div_yield / 10.0) < 0.015
            and abs(raw_ret + div_yield) > 0.03
        ):
            issues.append(
                f"corporate_actions_suspected_unit_mismatch:{code}:{ex_dt.date().isoformat()}"
            )
        # 3. Additive-hfq false-positive dividend storm guard (drop without open gap)
        if has_open and div_yield < 0.025 and raw_ret < -0.015:
            curr_o = float(grp.at[i, "open"])
            if curr_o > 0:
                open_gap = curr_o / prev_c - 1.0
                if open_gap > -0.25 * div_yield:
                    false_pos_counts[code] = false_pos_counts.get(code, 0) + 1

    for code, cnt in sorted(false_pos_counts.items()):
        if cnt >= 3:
            issues.append(f"corporate_actions_suspected_false_positive_dividends:{code}")
    return issues
