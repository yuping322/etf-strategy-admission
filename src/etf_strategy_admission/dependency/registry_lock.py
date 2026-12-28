"""Immutable strategy-bundle registry lock and dual-SHA256 passport verification."""

from __future__ import annotations

import importlib.metadata
import logging
from collections.abc import Collection
from datetime import datetime
from pathlib import Path
from typing import Any

import tomllib
import yaml

from ..core.hashing import sha256_file as _sha256_file
from ..core.io import atomic_write_text, ensure_relative_path, load_strict_json
from ..registry import RegisteredStrategy, StrategyRegistry
from .passport_verify import verify_etf_passport

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "etf_strategy_registry_lock/1.0"
SCHEMA_VERSION_V1_1 = "etf_strategy_registry_lock/1.1"
SUPPORTED_SCHEMA_VERSIONS = frozenset({SCHEMA_VERSION, SCHEMA_VERSION_V1_1})

# The 33 frozen formal strategies grandfathered before the in-repo passport loop.
# Modifying any grandfathered strategy's code, card, or profile triggers
# GRANDFATHERED_MODIFIED_REQUIRES_PASSPORT and requires issuing a fresh passport.
LEGACY_GRANDFATHERED_STRATEGIES: frozenset[str] = frozenset(
    {
        "etf_absorption_hrp",
        "etf_all_weather_es",
        "etf_all_weather_trend",
        "etf_bbi_broad",
        "etf_commodity_cta",
        "etf_contrarian_fear_greed",
        "etf_cta_donchian",
        "etf_dual_ma_gated",
        "etf_epo_lowcorr",
        "etf_erp_risk_parity",
        "etf_fixed_income_plus",
        "etf_global_offensive_trend",
        "etf_hrp_global",
        "etf_industry_rotation",
        "etf_lowvol_max_quality",
        "etf_lowvol_trend_beta",
        "etf_macro_curve_fx_erp",
        "etf_macro_rate_timing",
        "etf_momentum_classic",
        "etf_momentum_r2",
        "etf_momentum_return",
        "etf_momentum_rsrs",
        "etf_multi_sleeve_macd",
        "etf_option_vrp_skew_hrp",
        "etf_overnight_momentum",
        "etf_premium_discount",
        "etf_qdii_premium_guard",
        "etf_trend_risk_parity",
        "etf_uptrend_lowvol_pullback",
        "etf_usd_trend_gated",
        "etf_vol_managed_mm",
        "etf_vol_target_tsmom",
        "etf_zero_eq_defensive_parity",
    }
)


def _discover_verified_passports(
    item: RegisteredStrategy,
    *,
    project_root: Path,
    passports_dir: Path,
    now: datetime | None = None,
) -> dict[str, dict[str, str]]:
    """Find and verify all PASS passports for one registered strategy."""
    verified: dict[str, dict[str, str]] = {}
    if not passports_dir.is_dir():
        return verified
    prefix = f"{item.strategy_id}__"
    for path in sorted(passports_dir.glob(f"{prefix}*.passport.json")):
        try:
            raw = load_strict_json(path)
        except Exception as exc:
            logger.warning("Skipping unreadable passport %s: %s", path, exc)
            continue
        if not isinstance(raw, dict):
            continue
        raw_sid = raw.get("strategy_id")
        raw_ver = raw.get("strategy_version")
        raw_prof = raw.get("profile_id")
        if not isinstance(raw_sid, str) or raw_sid.strip() != item.strategy_id:
            continue
        if isinstance(raw_ver, str) and raw_ver.strip() and raw_ver.strip() != item.version:
            continue
        profile_id = raw_prof.strip() if isinstance(raw_prof, str) else ""
        if not profile_id:
            continue
        res = verify_etf_passport(
            path,
            project_root=project_root,
            registered=item,
            expected_strategy_id=item.strategy_id,
            expected_profile_id=profile_id,
            verify_logic=True,
            verify_weights=True,
            now=now,
        )
        if not res.valid:
            continue
        try:
            rel_path = path.resolve().relative_to(project_root.resolve()).as_posix()
        except ValueError:
            rel_path = str(path.resolve())
        verified[profile_id] = {
            "passport_path": rel_path,
            "passport_sha256": _sha256_file(path),
            "logic_sha256": str(raw.get("logic_sha256", "")),
            "weights_sha256": str(raw.get("weights_sha256", "")),
            "expires_at": str(raw.get("expires_at", "")),
        }
    return verified


def _resolve_passport_path_safe(
    raw_path: str,
    *,
    project_root: Path,
    lock_dir: Path,
) -> Path:
    p = Path(raw_path)
    root_resolved = project_root.resolve()
    lock_resolved = lock_dir.resolve()
    if p.is_absolute():
        resolved = p.resolve()
        if not (resolved.is_relative_to(root_resolved) or resolved.is_relative_to(lock_resolved)):
            raise ValueError(
                f"PASSPORT_PATH_TRAVERSAL: {raw_path!r} escapes project_root and lock directory"
            )
        return resolved
    return ensure_relative_path(root_resolved, p)


def build_registry_lock(
    registry: StrategyRegistry,
    *,
    project_root: Path,
    include_fixtures: bool = False,
    require_passport: bool = False,
    passports_dir: Path | None = None,
    grandfathered_strategies: Collection[str] = LEGACY_GRANDFATHERED_STRATEGIES,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a deterministic lock payload from discovered strategy bundles."""
    gf_set = frozenset(grandfathered_strategies)
    p_dir = (passports_dir or (project_root / "dependency" / "passports")).resolve()
    strategies: list[dict[str, Any]] = []
    for item in registry.list():
        if not include_fixtures and item.strategy_id.endswith("_fixture"):
            continue
        entry = _strategy_entry(item, project_root)
        if require_passport:
            passports = _discover_verified_passports(
                item,
                project_root=project_root,
                passports_dir=p_dir,
                now=now,
            )
            if passports:
                entry["admission_mode"] = "passport_verified"
                entry["approved_profiles"] = sorted(passports.keys())
                entry["passports"] = passports
            elif item.strategy_id in gf_set:
                entry["admission_mode"] = "legacy_grandfathered"
                entry["approved_profiles"] = []
                entry["passports"] = {}
            else:
                raise ValueError(
                    f"PASSPORT_REQUIRED: strategy {item.strategy_id}/{item.version} "
                    "has no verified PASS passport"
                )
        strategies.append(entry)
    if not strategies:
        raise ValueError("registry lock would contain no strategies")
    strategies.sort(key=lambda value: (str(value["strategy_id"]), str(value["version"])))
    return {
        "schema_version": SCHEMA_VERSION_V1_1 if require_passport else SCHEMA_VERSION,
        "project": "etf-strategy-admission",
        "strategies": strategies,
    }


def write_registry_lock(
    registry: StrategyRegistry,
    *,
    project_root: Path,
    output: Path,
    include_fixtures: bool = False,
    require_passport: bool = False,
    passports_dir: Path | None = None,
    grandfathered_strategies: Collection[str] = LEGACY_GRANDFATHERED_STRATEGIES,
    now: datetime | None = None,
) -> Path:
    payload = build_registry_lock(
        registry,
        project_root=project_root,
        include_fixtures=include_fixtures,
        require_passport=require_passport,
        passports_dir=passports_dir,
        grandfathered_strategies=grandfathered_strategies,
        now=now,
    )
    atomic_write_text(output, yaml.safe_dump(payload, sort_keys=False))
    return output


def verify_registry_lock(
    path: Path,
    registry: StrategyRegistry,
    *,
    project_root: Path,
    include_fixtures: bool = False,
    require_passport: bool = False,
    verify_weights: bool = True,
    grandfathered_strategies: Collection[str] = LEGACY_GRANDFATHERED_STRATEGIES,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify every locked card/profile/requirements hash, entrypoint, and (for v1.1) passports."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        return {
            "schema_version": None,
            "strategy_count": 0,
            "status": "BLOCK",
            "issues": ["registry_lock_not_mapping"],
        }
    issues: list[str] = []
    raw_schema = str(raw.get("schema_version", ""))
    if raw_schema not in SUPPORTED_SCHEMA_VERSIONS:
        issues.append("unsupported_registry_lock_schema")
    enforce_passports = require_passport or raw_schema == SCHEMA_VERSION_V1_1
    if require_passport and raw_schema != SCHEMA_VERSION_V1_1:
        issues.append("passport_lock_schema_required")

    try:
        expected = build_registry_lock(
            registry,
            project_root=project_root,
            include_fixtures=include_fixtures,
            require_passport=False,
        )
    except ValueError as exc:
        return {
            "schema_version": raw.get("schema_version"),
            "strategy_count": len(raw.get("strategies", []))
            if isinstance(raw.get("strategies"), list)
            else 0,
            "status": "BLOCK",
            "issues": [f"installed_registry:{exc}"],
        }

    actual = raw.get("strategies")
    if not isinstance(actual, list):
        return {
            "schema_version": raw.get("schema_version"),
            "strategy_count": 0,
            "status": "BLOCK",
            "issues": [*issues, "registry_lock_strategies_not_list"],
        }

    expected_by_key = {
        (str(item["strategy_id"]), str(item["version"])): item for item in expected["strategies"]
    }
    actual_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for idx, item in enumerate(actual):
        if not isinstance(item, dict):
            issues.append(f"registry_entry_malformed:index_{idx}")
            continue
        sid_raw = item.get("strategy_id")
        ver_raw = item.get("version")
        if not isinstance(sid_raw, str) or not sid_raw.strip():
            issues.append(f"registry_entry_missing_strategy_id:index_{idx}")
            continue
        if not isinstance(ver_raw, str) or not ver_raw.strip():
            issues.append(f"registry_entry_missing_version:{sid_raw.strip()}")
            continue
        key = (sid_raw.strip(), ver_raw.strip())
        if key in actual_by_key:
            issues.append(f"registry_entry_duplicate:{key[0]}/{key[1]}")
            continue
        actual_by_key[key] = item

    registered_by_key = {(item.strategy_id, item.version): item for item in registry.list()}
    gf_set = frozenset(grandfathered_strategies)

    for key in sorted(set(expected_by_key) | set(actual_by_key)):
        exp_entry = expected_by_key.get(key)
        act_entry = actual_by_key.get(key)
        base_match = _normalize_base_entry(exp_entry) == _normalize_base_entry(act_entry)
        if not base_match:
            if (
                enforce_passports
                and isinstance(act_entry, dict)
                and act_entry.get("admission_mode") == "legacy_grandfathered"
                and exp_entry is not None
            ):
                issues.append(f"GRANDFATHERED_MODIFIED_REQUIRES_PASSPORT:{key[0]}/{key[1]}")
            else:
                issues.append(f"registry_entry_mismatch:{key[0]}/{key[1]}")

        if enforce_passports and isinstance(act_entry, dict) and exp_entry is not None:
            mode = str(act_entry.get("admission_mode", ""))
            sid, ver = key
            if mode == "legacy_grandfathered":
                if sid not in gf_set:
                    issues.append(f"GRANDFATHERED_NOT_ALLOWED:{sid}/{ver}")
            elif mode == "passport_verified":
                approved = act_entry.get("approved_profiles") or []
                passports_map = act_entry.get("passports") or {}
                if (
                    not isinstance(approved, list)
                    or not approved
                    or not isinstance(passports_map, dict)
                ):
                    issues.append(f"PASSPORT_MISSING:{sid}/{ver}")
                else:
                    reg_item = registered_by_key.get((sid, ver))
                    for prof_id in approved:
                        prof_s = str(prof_id)
                        p_info = passports_map.get(prof_id)
                        if not isinstance(p_info, dict) or not p_info.get("passport_path"):
                            issues.append(f"PASSPORT_ENTRY_MISSING:{sid}/{prof_s}")
                            continue
                        try:
                            p_path = _resolve_passport_path_safe(
                                str(p_info["passport_path"]),
                                project_root=project_root,
                                lock_dir=path.parent,
                            )
                        except ValueError as exc:
                            issues.append(f"PASSPORT_INVALID:{sid}/{prof_s}:{exc}")
                            continue
                        if not p_path.is_file():
                            issues.append(f"PASSPORT_FILE_MISSING:{sid}/{prof_s}")
                            continue
                        actual_p_sha = _sha256_file(p_path)
                        if str(p_info.get("passport_sha256", "")) != actual_p_sha:
                            issues.append(f"PASSPORT_SHA256_MISMATCH:{sid}/{prof_s}")
                        vres = verify_etf_passport(
                            p_path,
                            project_root=project_root,
                            registered=reg_item,
                            expected_strategy_id=sid,
                            expected_profile_id=prof_s,
                            verify_logic=True,
                            verify_weights=verify_weights,
                            now=now,
                        )
                        if not vres.valid:
                            for err in vres.errors:
                                issues.append(f"PASSPORT_INVALID:{sid}/{prof_s}:{err}")
                        else:
                            p_raw = load_strict_json(p_path)
                            if str(p_info.get("logic_sha256", "")) != str(
                                p_raw.get("logic_sha256", "")
                            ):
                                issues.append(f"LOCK_LOGIC_SHA256_MISMATCH:{sid}/{prof_s}")
                            if str(p_info.get("weights_sha256", "")) != str(
                                p_raw.get("weights_sha256", "")
                            ):
                                issues.append(f"LOCK_WEIGHTS_SHA256_MISMATCH:{sid}/{prof_s}")
            else:
                issues.append(f"PASSPORT_REQUIRED:{sid}/{ver}")

    return {
        "schema_version": raw.get("schema_version"),
        "strategy_count": len(actual),
        "status": "PASS" if not issues else "BLOCK",
        "issues": issues,
    }


def verify_combo_admission_whitelist(
    combo_config_path: Path,
    lock_path: Path,
    *,
    grandfathered_strategies: Collection[str] = LEGACY_GRANDFATHERED_STRATEGIES,
) -> dict[str, Any]:
    """Verify every (strategy_id, profile_id) in a combo config is approved or grandfathered."""
    combo = yaml.safe_load(combo_config_path.read_text(encoding="utf-8")) or {}
    lock = yaml.safe_load(lock_path.read_text(encoding="utf-8")) or {}
    issues: list[str] = []

    if not isinstance(lock, dict) or lock.get("schema_version") != SCHEMA_VERSION_V1_1:
        return {
            "combo_config": str(combo_config_path),
            "status": "BLOCK",
            "issues": ["PASSPORT_LOCK_SCHEMA_REQUIRED"],
        }

    gf_set = frozenset(grandfathered_strategies)
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    by_sid_list: dict[str, list[dict[str, Any]]] = {}
    for item in lock.get("strategies") or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("strategy_id", "")).strip()
        ver = str(item.get("version", "")).strip()
        if not sid:
            continue
        if ver:
            by_key[(sid, ver)] = item
        by_sid_list.setdefault(sid, []).append(item)

    raw_entries = (combo.get("strategies") if isinstance(combo, dict) else None) or (
        combo.get("sleeves") if isinstance(combo, dict) else None
    )
    if not isinstance(raw_entries, list) or not raw_entries:
        return {
            "combo_config": str(combo_config_path),
            "status": "BLOCK",
            "issues": ["COMBO_ENTRIES_MISSING_OR_EMPTY"],
        }

    for item in raw_entries:
        if not isinstance(item, dict):
            issues.append("COMBO_ENTRY_MALFORMED")
            continue
        sid = str(item.get("strategy_id", "")).strip()
        ver = str(item.get("version", "")).strip()
        prof = str(item.get("profile_id", item.get("profile", ""))).strip()
        if not sid:
            issues.append("COMBO_ENTRY_MISSING_STRATEGY_ID")
            continue
        locked: dict[str, Any] | None = None
        if ver:
            locked = by_key.get((sid, ver))
        else:
            candidates = by_sid_list.get(sid, [])
            if len(candidates) == 1:
                locked = candidates[0]
            elif len(candidates) > 1:
                issues.append(f"AMBIGUOUS_STRATEGY_VERSION:{sid}")
                continue
        if locked is None:
            ref = f"{sid}/{ver}" if ver else sid
            issues.append(f"STRATEGY_NOT_IN_LOCK:{ref}")
            continue
        mode = str(locked.get("admission_mode", ""))
        if mode == "legacy_grandfathered":
            if sid not in gf_set:
                issues.append(f"GRANDFATHERED_NOT_ALLOWED:{sid}")
            continue
        if mode == "passport_verified":
            approved = list(locked.get("approved_profiles") or [])
            if not prof:
                issues.append(f"PROFILE_ID_MISSING:{sid}")
            elif prof not in approved:
                issues.append(f"PROFILE_NOT_PASSPORT_APPROVED:{sid}/{prof}")
        else:
            issues.append(f"STRATEGY_MISSING_ADMISSION_MODE:{sid}")

    return {
        "combo_config": str(combo_config_path),
        "status": "PASS" if not issues else "BLOCK",
        "issues": issues,
    }


def _normalize_base_entry(entry: dict[str, Any] | None) -> dict[str, Any]:
    if entry is None:
        return {}
    # Source and installed registries necessarily have different resource paths;
    # exclude v1.1 passport metadata when comparing core bundle file hashes.
    excluded = {"bundle", "admission_mode", "approved_profiles", "passports"}
    return {key: value for key, value in entry.items() if key not in excluded}


def _strategy_entry(item: RegisteredStrategy, project_root: Path) -> dict[str, Any]:
    card = item.card_path
    bundle = item.bundle_root or card.parent
    profiles = {
        path.stem: _sha256_file(path) for path in sorted((bundle / "profiles").glob("*.yaml"))
    }
    requirement = item.data_requirements_path
    package_name, package_version = _package_identity(bundle, item.strategy_entrypoint)
    module_hash = _strategy_module_hash(bundle, item.strategy_entrypoint)
    try:
        bundle_ref: str = str(bundle.relative_to(project_root))
    except ValueError:
        bundle_ref = str(bundle)
    return {
        "strategy_id": item.strategy_id,
        "version": item.version,
        "distribution": package_name,
        "distribution_version": package_version,
        "bundle": bundle_ref,
        "strategy_entrypoint": item.strategy_entrypoint,
        "strategy_module_sha256": module_hash,
        "card_sha256": _sha256_file(card),
        "profile_sha256": profiles,
        "data_requirements_sha256": _sha256_file(requirement)
        if requirement is not None and requirement.exists()
        else "",
    }


def _package_identity(bundle: Path, entrypoint: str = "") -> tuple[str, str]:
    path = bundle / "pyproject.toml"
    if not path.exists():
        module_name = entrypoint.split(":", 1)[0]
        pkg_map = importlib.metadata.packages_distributions()
        candidates = [module_name]
        top_level = module_name.split(".", 1)[0]
        if top_level and top_level != module_name:
            candidates.append(top_level)
        for key in candidates:
            distributions = pkg_map.get(key, [])
            if distributions:
                name = distributions[0]
                try:
                    return name, importlib.metadata.version(name)
                except importlib.metadata.PackageNotFoundError:
                    pass
        if entrypoint:
            selected = importlib.metadata.entry_points().select(
                group="etf_strategy_admission.intent_builders"
            )
            for ep in selected:
                if ep.value == entrypoint or (module_name and ep.module == module_name):
                    dist = getattr(ep, "dist", None)
                    if dist is not None:
                        dist_name = str(dist.metadata.get("Name") or dist.name or "")
                        dist_ver = str(dist.version or "")
                        if dist_name:
                            return dist_name, dist_ver
        return "", ""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    project = raw.get("project", {})
    return str(project.get("name", "")), str(project.get("version", ""))


def _strategy_module_hash(bundle: Path, entrypoint: str) -> str:
    module_name = entrypoint.split(":", 1)[0].rsplit(".", 1)[-1]
    if not module_name:
        return ""
    candidates = (bundle / f"{module_name}.py", bundle.parent / f"{module_name}.py")
    for candidate in candidates:
        if candidate.exists():
            return _sha256_file(candidate)
    return ""
