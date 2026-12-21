"""Forward daily paper controller and immutable job artifacts."""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import multiprocessing
import os
import pickle
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from .accounting import TargetWeightAccount
from .artifacts import sha256_file, sha256_json, write_json
from .automated_governance import load_technical_evidence_set
from .config import StrategyAllocation
from .data.bundle import verify_bundle_manifest
from .data.catalog import DataCatalog, DatasetSpec
from .data.contracts import ETFDataProvider, validate_instrument_master, validate_price_panel
from .data.trading_calendar import calendar_hash, calendar_id, sessions
from .data.universe import build_membership, load_universe_definition, membership_hash
from .data.views import StrategyDataView
from .execution import execute_rebalance
from .forward import (
    ForwardState,
    ForwardStateCorruptionError,
    load_forward_daily_pnl,
    load_forward_state,
    read_forward_target,
    session_path,
    settle_forward_plan_v4,
    write_forward_plan_v4,
)
from .intent.validation import validate_intents
from .models import DecisionContext, ExecutionScenario, PortfolioStateView, PositionSnapshot
from .portfolio import PortfolioAllocator, load_portfolio_policy
from .profiles import load_profile
from .registry import StrategyRegistry
from .runner import _evaluate_strategy, _should_rebalance
from .runtime_spec import build_runtime_spec
from .strategy_api import StrategyRequest

DEFAULT_STRATEGIES = (
    ("etf_momentum_return", "v2", "analysis_v2_v2"),
    ("etf_momentum_classic", "v1", "jk2bt_v1"),
    ("etf_momentum_r2", "v1", "jk2bt_v1"),
    ("etf_epo_lowcorr", "v1", "jk2bt_v1"),
    ("etf_premium_discount", "v1", "jk2bt_v1"),
    ("etf_momentum_rsrs", "v1", "jk2bt_v1"),
    ("etf_bbi_broad", "v1", "jk2bt_v1"),
    ("etf_industry_rotation", "v1", "jk2bt_v1"),
)

LEGACY_DECISION_TIMING_VERSION = "t_close_1601/v1"
POST_BUNDLE_KNOWN_AT_TIMING_VERSION = "post_bundle_known_at/v1"


@dataclass(frozen=True)
class DailyPaperConfig:
    schema_version: str
    timezone: str
    state_dir: Path
    report_dir: Path
    mode: str
    book_id: str
    initial_capital: float
    strategies: tuple[StrategyAllocation, ...]
    scenario: ExecutionScenario
    release_id: str = "workspace"
    release_sha256: str = ""
    evidence_mode: str = "engineering"
    evidence_set_id: str = ""
    decision_timing_version: str = LEGACY_DECISION_TIMING_VERSION
    forward_eligibility: Path | None = None
    data_policy: Path | None = None
    release_manifest: Path | None = None
    data_bundle_root: Path | None = None
    technical_evidence_set: Path | None = None
    universe_memberships: Path | None = None
    strategy_timeout_seconds: int = 180
    forward_start_after: str = ""
    portfolio_policy: Path | None = None
    hard_risk_blocks: bool = True


def _trading_date(value: object, *, timezone: str) -> pd.Timestamp:
    """Project a timestamp-like value onto the configured trading-day date."""
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_convert(timezone).tz_localize(None)
    return timestamp.normalize()


def _strict_bool(value: Any, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"configuration field '{field}' must be a boolean, got {value!r}")


def _to_utc_series(series: pd.Series, *, default_tz: str = "Asia/Shanghai") -> pd.Series:
    """Convert potentially mixed-timezone timestamps to UTC, localizing naive values first."""
    converted: list[pd.Timestamp] = []
    for raw in series:
        if raw is None:
            converted.append(pd.NaT)
            continue
        try:
            if pd.isna(raw):
                converted.append(pd.NaT)
                continue
        except (TypeError, ValueError):
            pass
        try:
            ts = pd.Timestamp(raw)
        except (ValueError, TypeError):
            converted.append(pd.NaT)
            continue
        if pd.isna(ts):
            converted.append(pd.NaT)
            continue
        if ts.tzinfo is None:
            converted.append(ts.tz_localize(default_tz).tz_convert("UTC"))
        else:
            converted.append(ts.tz_convert("UTC"))
    return pd.Series(converted, index=series.index, dtype="datetime64[ns, UTC]")


@contextlib.contextmanager
def _state_dir_lock(state_root: Path) -> Iterator[None]:
    """Acquire a non-blocking exclusive process lock on state_root."""
    state_root.mkdir(parents=True, exist_ok=True)
    lock_path = state_root / ".daily_paper.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"another daily_paper process holds the exclusive lock: {lock_path}"
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_publish_job_manifest(job_root: Path, payload: dict[str, Any]) -> None:
    """Publish a job manifest atomically via a randomized staging directory."""
    job_root.parent.mkdir(parents=True, exist_ok=True)
    if job_root.exists():
        manifest_path = job_root / "manifest.json"
        tmp = job_root / f".manifest.json.{os.getpid()}.{uuid.uuid4().hex[:8]}.writing"
        try:
            tmp.write_text(
                json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8"
            )
            os.replace(tmp, manifest_path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return
    staging = job_root.parent / f".staging_{job_root.name}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=False)
    try:
        write_json(staging / "manifest.json", payload)
        os.replace(staging, job_root)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def load_daily_config(path: str | Path) -> DailyPaperConfig:
    config_path = Path(path).expanduser().resolve()
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if raw.get("schema_version") not in {"etf_daily_paper/1.0", "etf_daily_paper/2.0"}:
        raise ValueError("unsupported daily paper config schema")
    roots = raw.get("paths", {})

    def _cfg_rel(value: object | None) -> Path | None:
        if value is None or str(value).strip() == "":
            return None
        candidate = Path(str(value)).expanduser()
        return candidate if candidate.is_absolute() else (config_path.parent / candidate).resolve()

    items = raw.get("strategies") or [
        {"strategy_id": sid, "version": ver, "profile_id": profile, "allocation": 0.0}
        for sid, ver, profile in DEFAULT_STRATEGIES
    ]
    allocations = tuple(
        StrategyAllocation(
            strategy_id=str(item["strategy_id"]),
            version=str(item["version"]),
            allocation=float(item.get("allocation", 0.0)),
            profile_id=str(item.get("profile_id", "jk2bt_v1")),
            run_state=str(item.get("run_state", "ACTIVE")),
            required=_strict_bool(item.get("required", False), field="required"),
            enabled=_strict_bool(item.get("enabled", True), field="enabled"),
            forward_start_after=str(item.get("forward_start_after", "")),
            forward_eligibility=_cfg_rel(item.get("forward_eligibility")),
            freeze_manifest=_cfg_rel(item.get("freeze_manifest")),
        )
        for item in items
    )
    scenario_raw = raw.get("execution", {})
    scenario = ExecutionScenario(
        scenario_id=str(scenario_raw.get("scenario_id", "paper_next_open_v1")),
        execution_model="next_open",
        commission_rate=float(scenario_raw.get("commission_rate", 0.0003)),
        exchange_fee_rate=float(scenario_raw.get("exchange_fee_rate", 0.0001)),
        tax_rate=float(scenario_raw.get("tax_rate", 0.0)),
        slippage_bps=float(scenario_raw.get("slippage_bps", 1.0)),
        impact_bps=float(scenario_raw.get("impact_bps", 0.0)),
        premium_discount_bps=float(scenario_raw.get("premium_discount_bps", 0.0)),
        participation_rate=float(scenario_raw.get("participation_rate", 0.02)),
        min_trade_notional=float(scenario_raw.get("min_trade_notional", 10_000.0)),
        lot_size=int(scenario_raw.get("lot_size", 100)),
        auto_size_down_for_fees=_strict_bool(
            scenario_raw.get("auto_size_down_for_fees", True), field="auto_size_down_for_fees"
        ),
        policy_id="etf_execution_policy",
        policy_version="2.0",
    )
    mode = str(raw.get("mode", "experimental_paper"))
    evidence_mode = str(
        raw.get("evidence_mode", "official" if mode == "official_paper" else "engineering")
    )

    def config_relative(value: object | None) -> Path | None:
        if value is None or str(value).strip() == "":
            return None
        candidate = Path(str(value)).expanduser()
        return candidate if candidate.is_absolute() else (config_path.parent / candidate).resolve()

    return DailyPaperConfig(
        schema_version=str(raw["schema_version"]),
        timezone=str(raw.get("timezone", "Asia/Shanghai")),
        state_dir=Path(str(roots.get("state", ".etf-strategy-admission/state"))),
        report_dir=Path(str(roots.get("reports", ".etf-strategy-admission/reports"))),
        mode=mode,
        book_id=str(raw.get("book_id", "forward_paper_daily_v4")),
        initial_capital=float(raw.get("initial_capital", 1_000_000.0)),
        strategies=allocations,
        scenario=scenario,
        release_id=str(raw.get("release_id", "workspace")),
        release_sha256=str(raw.get("release_sha256", "")),
        evidence_mode=evidence_mode,
        evidence_set_id=str(raw.get("evidence_set_id", "")),
        decision_timing_version=str(
            raw.get("decision_timing_version", LEGACY_DECISION_TIMING_VERSION)
        ),
        forward_eligibility=config_relative(raw.get("forward_eligibility")),
        data_policy=config_relative(raw.get("data_policy")),
        release_manifest=config_relative(raw.get("release_manifest")),
        data_bundle_root=config_relative(raw.get("data_bundle_root")),
        technical_evidence_set=config_relative(raw.get("technical_evidence_set")),
        universe_memberships=config_relative(
            roots.get("universe_memberships", "universe_memberships.yaml")
        ),
        strategy_timeout_seconds=int(raw.get("strategy_timeout_seconds", 180)),
        forward_start_after=str(raw.get("forward_start_after", "")),
        portfolio_policy=config_relative(raw.get("portfolio_policy")),
        hard_risk_blocks=_strict_bool(raw.get("hard_risk_blocks", True), field="hard_risk_blocks"),
    )


def run_daily_paper(
    config: DailyPaperConfig,
    *,
    provider: ETFDataProvider,
    registry: StrategyRegistry,
    target_date: str = "auto",
    state_dir: Path | None = None,
    report_dir: Path | None = None,
    job_id: str | None = None,
    forward_eligibility: Path | None = None,
    data_policy: Path | None = None,
    release_manifest: Path | None = None,
    data_bundle_root: Path | None = None,
    technical_evidence_set: Path | None = None,
    strategy_filter: tuple[str, ...] | None = None,
    portfolio_policy: Path | None = None,
) -> dict[str, Any]:
    release_id = os.environ.get("ETF_ADMISSION_RELEASE_ID", config.release_id)
    release_sha256 = os.environ.get("ETF_ADMISSION_RELEASE_SHA256", config.release_sha256)
    config = DailyPaperConfig(
        **{
            **config.__dict__,
            "release_id": release_id,
            "release_sha256": release_sha256,
            "forward_eligibility": forward_eligibility or config.forward_eligibility,
            "data_policy": data_policy or config.data_policy,
            "release_manifest": release_manifest or config.release_manifest,
            "data_bundle_root": data_bundle_root or config.data_bundle_root,
            "technical_evidence_set": technical_evidence_set or config.technical_evidence_set,
        }
    )
    enabled_strategies = tuple(
        item for item in config.strategies if item.enabled and item.run_state.upper() != "DISABLED"
    )
    if not enabled_strategies:
        raise ValueError("daily paper config must contain at least one enabled strategy")
    active_strategies = enabled_strategies
    if strategy_filter is not None:
        wanted = set(strategy_filter)
        active_strategies = tuple(item for item in enabled_strategies if item.strategy_id in wanted)
        if not active_strategies:
            raise ValueError(f"no enabled strategies match strategy_filter: {sorted(wanted)}")
    config = DailyPaperConfig(**{**config.__dict__, "strategies": active_strategies})
    automated_mode = config.mode == "personal_paper" or config.evidence_mode == "automated"
    if automated_mode or config.technical_evidence_set is not None:
        if config.technical_evidence_set is None:
            raise ValueError("personal forward requires --technical-evidence-set")
        evidence, evidence_paths = load_technical_evidence_set(config.technical_evidence_set)
        release_raw = json.loads(evidence_paths["release_manifest"].read_text(encoding="utf-8"))
        config = DailyPaperConfig(
            **{
                **config.__dict__,
                "evidence_mode": "automated",
                "evidence_set_id": str(evidence.get("evidence_set_id", "")),
                "data_policy": evidence_paths["data_policy"],
                "forward_eligibility": evidence_paths["eligibility"],
                "release_manifest": evidence_paths["release_manifest"],
                "release_id": str(release_raw.get("release_id", config.release_id)),
                "release_sha256": str(release_raw.get("release_sha256", config.release_sha256)),
            }
        )
    if config.forward_eligibility is not None:
        config = DailyPaperConfig(
            **{
                **config.__dict__,
                "forward_eligibility": _resolve_json_artifact(
                    config.forward_eligibility, "forward_eligibility.json"
                ),
            }
        )
    if config.data_policy is not None:
        config = DailyPaperConfig(
            **{
                **config.__dict__,
                "data_policy": _resolve_json_artifact(
                    config.data_policy, "data_governance_policy.json"
                ),
            }
        )
    if config.release_manifest is not None:
        config = DailyPaperConfig(
            **{
                **config.__dict__,
                "release_manifest": _resolve_json_artifact(
                    config.release_manifest, "release_manifest.json"
                ),
            }
        )
    governance_receipt: dict[str, Any] | None = None
    strategy_eligibilities: dict[tuple[str, str], dict[str, Any]] = {}
    if automated_mode:
        missing = [
            name
            for name, path in (
                ("data_policy", config.data_policy),
                ("release_manifest", config.release_manifest),
            )
            if path is None or not path.exists()
        ]
        if not any(
            (alloc.forward_eligibility or config.forward_eligibility) is not None
            for alloc in config.strategies
        ):
            missing.insert(0, "forward_eligibility")
        if missing:
            raise ValueError(f"personal forward requires explicit artifacts: {missing}")
        policy_path = config.data_policy
        release_manifest_path = config.release_manifest
        if policy_path is None or release_manifest_path is None:
            raise ValueError("personal forward artifact resolution failed")
        for alloc in config.strategies:
            raw_elig_path = alloc.forward_eligibility or config.forward_eligibility
            if raw_elig_path is None:
                raise ValueError(
                    f"personal forward requires forward_eligibility for "
                    f"{alloc.strategy_id}/{alloc.version}"
                )
            resolved_elig = _resolve_json_artifact(raw_elig_path, "forward_eligibility.json")
            if not resolved_elig.exists():
                raise ValueError(
                    f"personal forward eligibility missing for {alloc.strategy_id}/{alloc.version}"
                )
            eligibility = json.loads(resolved_elig.read_text(encoding="utf-8"))
            if eligibility.get("allowed") is not True:
                raise ValueError(
                    f"automated forward eligibility is blocked for "
                    f"{alloc.strategy_id}/{alloc.version}: "
                    f"{eligibility.get('hard_blocks', [])}"
                )
            if eligibility.get("evidence_class") != "automated":
                raise ValueError("personal forward eligibility evidence_class must be automated")
            if (
                eligibility.get("strategy_id") != alloc.strategy_id
                or eligibility.get("strategy_version") != alloc.version
            ):
                raise ValueError(
                    f"personal forward eligibility identity mismatch for "
                    f"{alloc.strategy_id}/{alloc.version}"
                )
            strategy_eligibilities[(alloc.strategy_id, alloc.version)] = eligibility
        if config.release_sha256.startswith("pending"):
            raise ValueError("personal forward release_sha256 cannot be pending")
        release_raw = json.loads(release_manifest_path.read_text(encoding="utf-8"))
        declared_release = str(release_raw.get("release_sha256", ""))
        if declared_release and declared_release != config.release_sha256:
            raise ValueError("release manifest hash does not match configured release_sha256")
        bundle_root = config.data_bundle_root
        if bundle_root is None or not bundle_root.exists():
            raise ValueError("personal forward requires an explicit immutable data bundle path")
        policy_raw = json.loads(policy_path.read_text(encoding="utf-8"))
        if policy_raw.get("technical_status") != "PASS":
            raise ValueError(f"technical data policy blocked: {policy_raw.get('hard_blocks', [])}")
        bundle_manifest = bundle_root / "bundle_manifest.yaml"
        bundle_receipt = verify_bundle_manifest(bundle_root)
        if bundle_receipt.get("status") != "PASS":
            raise ValueError(f"technical data bundle blocked: {bundle_receipt.get('issues', [])}")
        if not bundle_manifest.is_file():
            raise ValueError("personal forward bundle manifest is missing")
        manifest_raw = yaml.safe_load(bundle_manifest.read_text(encoding="utf-8")) or {}
        policy_bundle_id = str(policy_raw.get("bundle_id") or "").strip()
        active_bundle_id = str(
            bundle_receipt.get("bundle_id") or manifest_raw.get("bundle_id") or ""
        ).strip()
        if policy_bundle_id and active_bundle_id and policy_bundle_id != active_bundle_id:
            raise ValueError("technical policy does not match the active bundle id")
        policy_provider = str(policy_raw.get("provider") or "").strip()
        active_provider = str(
            bundle_receipt.get("source_provider") or manifest_raw.get("source_provider") or ""
        ).strip()
        if policy_provider and active_provider and policy_provider != active_provider:
            raise ValueError("technical policy provider does not match the active bundle")
        for meta_key in ("adjustment_policy", "known_at_policy", "pit_policy"):
            expected_meta = str(policy_raw.get(meta_key) or "").strip()
            actual_meta = str(manifest_raw.get(meta_key) or "").strip()
            if expected_meta and actual_meta and expected_meta != actual_meta:
                raise ValueError(
                    f"technical policy {meta_key} does not match the active bundle: "
                    f"{expected_meta} != {actual_meta}"
                )
        policy_schemas = policy_raw.get("dataset_schemas")
        active_schemas = manifest_raw.get("dataset_schemas")
        if isinstance(policy_schemas, dict) and policy_schemas and isinstance(active_schemas, dict):
            for ds_name, expected_ver in policy_schemas.items():
                if active_schemas.get(ds_name) != expected_ver:
                    raise ValueError(
                        f"technical policy dataset_schemas mismatch for {ds_name}: "
                        f"{expected_ver} != {active_schemas.get(ds_name)}"
                    )
    if config.evidence_mode == "official" or config.mode == "official_paper":
        missing = [
            name
            for name, path in (
                ("data_policy", config.data_policy),
                ("release_manifest", config.release_manifest),
            )
            if path is None or not path.exists()
        ]
        if not any(
            (alloc.forward_eligibility or config.forward_eligibility) is not None
            for alloc in config.strategies
        ):
            missing.insert(0, "forward_eligibility")
        if missing:
            raise ValueError(f"official forward requires explicit artifacts: {missing}")
        policy_path = config.data_policy
        release_manifest_path = config.release_manifest
        if policy_path is None or release_manifest_path is None:
            raise ValueError("official forward artifact resolution failed")
        if config.evidence_set_id.strip() == "":
            raise ValueError("official forward requires an explicit evidence set")
        for alloc in config.strategies:
            raw_elig_path = alloc.forward_eligibility or config.forward_eligibility
            if raw_elig_path is None:
                raise ValueError(
                    f"official forward requires forward_eligibility for "
                    f"{alloc.strategy_id}/{alloc.version}"
                )
            resolved_elig = _resolve_json_artifact(raw_elig_path, "forward_eligibility.json")
            if not resolved_elig.exists():
                raise ValueError(
                    f"official forward eligibility missing for {alloc.strategy_id}/{alloc.version}"
                )
            eligibility = json.loads(resolved_elig.read_text(encoding="utf-8"))
            if eligibility.get("allowed") is not True:
                raise ValueError(
                    f"forward eligibility is blocked for {alloc.strategy_id}/{alloc.version}: "
                    f"{eligibility.get('hard_blocks', [])}"
                )
            if eligibility.get("evidence_class") != "official":
                raise ValueError("forward eligibility evidence_class must be official")
            if (
                eligibility.get("strategy_id") != alloc.strategy_id
                or eligibility.get("strategy_version") != alloc.version
            ):
                raise ValueError(
                    f"forward eligibility identity mismatch for {alloc.strategy_id}/{alloc.version}"
                )
            strategy_eligibilities[(alloc.strategy_id, alloc.version)] = eligibility
        if config.release_sha256.startswith("pending"):
            raise ValueError("official forward release_sha256 cannot be pending")
        release_raw = json.loads(release_manifest_path.read_text(encoding="utf-8"))
        declared_release = str(release_raw.get("release_sha256", ""))
        if declared_release and declared_release != config.release_sha256:
            raise ValueError("release manifest hash does not match configured release_sha256")
        bundle_root = config.data_bundle_root
        if bundle_root is None:
            raise ValueError("official forward requires an explicit immutable data bundle path")
        from .governance import verify_data_policy

        governance_receipt = verify_data_policy(policy_path, bundle_root)
        if governance_receipt["status"] != "PASS":
            raise ValueError(f"data policy conformance blocked: {governance_receipt['issues']}")
        from .governance import persist_data_policy_receipt

        persist_data_policy_receipt(governance_receipt, policy_path.parent)
    state_root = (state_dir or config.state_dir).expanduser().resolve()
    reports = (report_dir or config.report_dir).expanduser().resolve()
    with _state_dir_lock(state_root):
        return _run_daily_paper_locked(
            config=config,
            enabled_strategies=enabled_strategies,
            automated_mode=automated_mode,
            governance_receipt=governance_receipt,
            strategy_eligibilities=strategy_eligibilities,
            provider=provider,
            registry=registry,
            target_date=target_date,
            state_root=state_root,
            reports=reports,
            job_id=job_id,
            portfolio_policy=portfolio_policy,
        )


def _run_daily_paper_locked(
    *,
    config: DailyPaperConfig,
    enabled_strategies: tuple[StrategyAllocation, ...],
    automated_mode: bool,
    governance_receipt: dict[str, Any] | None,
    strategy_eligibilities: dict[tuple[str, str], dict[str, Any]],
    provider: ETFDataProvider,
    registry: StrategyRegistry,
    target_date: str,
    state_root: Path,
    reports: Path,
    job_id: str | None,
    portfolio_policy: Path | None,
) -> dict[str, Any]:
    _ensure_book_config(state_root, config, book_strategies=enabled_strategies)
    prices = provider.prices("1900-01-01", "2100-01-01")
    instruments = provider.instrument_master()
    validate_instrument_master(instruments)
    validate_price_panel(prices)
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    today = _trading_date(pd.Timestamp.now(tz=config.timezone), timezone=config.timezone)
    latest_price_date = _trading_date(prices["trade_date"].max(), timezone=config.timezone)
    earliest_price_date = _trading_date(prices["trade_date"].min(), timezone=config.timezone)
    cal_upper = max(today, latest_price_date)
    if target_date != "auto":
        cal_upper = max(cal_upper, _trading_date(target_date, timezone=config.timezone))
    calendar = sessions(
        earliest_price_date - pd.Timedelta(days=31), cal_upper + pd.Timedelta(days=31)
    )
    calendar_sha256 = calendar_hash(calendar)
    if target_date == "auto":
        if today not in set(calendar):
            return _write_terminal_job(
                state_root,
                reports,
                date=today.date().isoformat(),
                status="NO_NEW_SESSION",
                reason="exchange_closed",
                config=config,
                latest_data_date=latest_price_date.date().isoformat(),
                calendar_sha256=calendar_sha256,
            )
        as_of = today
    else:
        as_of = _trading_date(target_date, timezone=config.timezone)
        if as_of not in set(calendar):
            return _write_terminal_job(
                state_root,
                reports,
                date=as_of.date().isoformat(),
                status="NO_NEW_SESSION",
                reason="exchange_closed",
                config=config,
                latest_data_date=latest_price_date.date().isoformat(),
                calendar_sha256=calendar_sha256,
            )
    if latest_price_date != as_of:
        reason = "stale_market_data" if latest_price_date < as_of else "future_market_data"
        return _write_terminal_job(
            state_root,
            reports,
            date=as_of.date().isoformat(),
            status="DATA_BLOCKED",
            reason=reason,
            config=config,
            latest_data_date=latest_price_date.date().isoformat(),
            calendar_sha256=calendar_sha256,
        )
    if automated_mode or config.evidence_mode == "official" or config.mode == "official_paper":
        for alloc in config.strategies:
            eligibility = strategy_eligibilities.get((alloc.strategy_id, alloc.version))
            if eligibility is None:
                raise ValueError(
                    f"forward eligibility is missing for {alloc.strategy_id}/{alloc.version}"
                )
            start = _trading_date(eligibility.get("valid_from", ""), timezone=config.timezone)
            end = _trading_date(eligibility.get("valid_until", ""), timezone=config.timezone)
            cutoff_raw = (
                alloc.forward_start_after
                or str(eligibility.get("forward_start_after", "")).strip()
                or config.forward_start_after
            )
            if cutoff_raw:
                cutoff = _trading_date(cutoff_raw, timezone=config.timezone)
            elif not pd.isna(start):
                cutoff = start - pd.Timedelta(days=1)
            else:
                cutoff = _trading_date("2026-07-31", timezone=config.timezone)
            if (
                pd.isna(start)
                or pd.isna(end)
                or as_of.normalize() < start
                or as_of.normalize() > end
            ):
                raise ValueError(
                    f"target date is outside forward eligibility validity window for "
                    f"{alloc.strategy_id}/{alloc.version}"
                )
            if as_of.normalize() <= cutoff:
                raise ValueError(
                    f"personal/official forward for {alloc.strategy_id}/{alloc.version} "
                    f"starts on the first trading day after {cutoff.date().isoformat()}"
                )
            first_forward = calendar[calendar > cutoff]
            strategy_sessions = state_root / "paper" / f"strategy_id={alloc.strategy_id}"
            has_forward_plan = any(strategy_sessions.glob("trade_date=*/plan_manifest.json"))
            if (
                len(first_forward)
                and not has_forward_plan
                and as_of.normalize() != pd.Timestamp(first_forward[0]).normalize()
            ):
                # A late data publication or a missed cron invocation must not
                # silently move the official start date.  Materialize an
                # engineering recovery HOLD for the missed first date; the normal
                # controller will settle it and continue with the current date.
                _materialize_initial_forward_recovery(
                    config,
                    state_root / "paper",
                    pd.Timestamp(first_forward[0]),
                    pd.Timestamp(first_forward[1])
                    if len(first_forward) > 1
                    else _next_session(calendar, pd.Timestamp(first_forward[0])),
                    strategy_id=alloc.strategy_id,
                    strategy_version=alloc.version,
                )
    catalog = DataCatalog(provider, datasets=_catalog_specs())
    frames = catalog.load_frames("1900-01-01", str(as_of.date()))
    frames["etf_market_daily"] = prices.loc[prices["trade_date"].le(as_of)].copy()
    snapshot = catalog.freeze("1900-01-01", str(as_of.date()), frames=frames)
    bundle_hash = snapshot.fingerprint
    job_date = as_of.date().isoformat()
    release_token = config.release_sha256[:12] or "workspace"
    job_id = job_id or f"daily_paper_{job_date}_{bundle_hash[:12]}_{release_token}"
    job_root = state_root / "jobs" / f"job_id={job_id}"
    if (job_root / "manifest.json").exists():
        return json.loads((job_root / "manifest.json").read_text(encoding="utf-8"))
    registry_hash = sha256_json(
        [
            {"strategy_id": x.strategy_id, "version": x.version, "card": str(x.card_path)}
            for x in registry.list()
        ]
    )
    results: list[dict[str, Any]] = []
    for allocation in config.strategies:
        result = _run_one_isolated(
            config=config,
            allocation=allocation,
            provider=provider,
            registry=registry,
            instruments=instruments,
            frames=frames,
            as_of=as_of,
            calendar=calendar,
            state_root=state_root,
            bundle_hash=bundle_hash,
            registry_hash=registry_hash,
        )
        results.append(result)
    statuses = {str(row.get("status")) for row in results}
    overall = (
        "FAILED"
        if statuses
        and statuses <= {"FAILED", "BLOCKED_ACCOUNTING", "BLOCKED_DATA", "BLOCKED_SIGNAL"}
        else ("PARTIAL" if statuses - {"PASS"} else "PASS")
    )
    resolved_portfolio_policy = portfolio_policy or config.portfolio_policy
    portfolio_summary: dict[str, Any] | None = None
    if resolved_portfolio_policy is not None:
        portfolio_summary = _run_portfolio_layer(
            config=config,
            policy_path=resolved_portfolio_policy,
            strategy_results=results,
            instruments=instruments,
            frames=frames,
            as_of=as_of,
            calendar=calendar,
            state_root=state_root,
            bundle_hash=bundle_hash,
            registry_hash=registry_hash,
            price_basis=str(getattr(provider, "price_basis", "qfq_legacy") or "qfq_legacy"),
        )
    manifest: dict[str, Any] = {
        "schema_version": "daily_paper_job/1.0",
        "job_id": job_id,
        "trade_date": job_date,
        "status": overall,
        "bundle_sha256": bundle_hash,
        "registry_sha256": registry_hash,
        "calendar_id": calendar_id(),
        "calendar_sha256": calendar_sha256,
        "data_latest_date": latest_price_date.date().isoformat(),
        "release_id": config.release_id,
        "release_sha256": config.release_sha256,
        "governance_receipt": governance_receipt,
        "strategies": results,
    }
    if portfolio_summary is not None:
        manifest["portfolio"] = portfolio_summary
    _atomic_publish_job_manifest(job_root, manifest)
    return manifest


def _run_one_isolated(**kwargs: Any) -> dict[str, Any]:
    allocation = kwargs["allocation"]
    config = kwargs["config"]
    state_root = kwargs["state_root"]
    as_of = kwargs["as_of"]
    child_kwargs = {k: v for k, v in kwargs.items() if k != "provider"}
    child_kwargs["provider"] = None
    with tempfile.TemporaryDirectory(prefix=f"etf_paper_ipc_{allocation.strategy_id}_") as ipc_dir:
        result_file = Path(ipc_dir) / "result.json"
        process: Any = None
        spawn_ctx = multiprocessing.get_context("spawn")
        try:
            process = spawn_ctx.Process(
                target=_strategy_process_entry,
                args=(str(result_file), child_kwargs),
                name=f"etf-paper-{allocation.strategy_id}",
            )
            process.start()
        except (pickle.PicklingError, TypeError, AttributeError):
            fork_ctx = multiprocessing.get_context("fork")
            process = fork_ctx.Process(
                target=_strategy_process_entry,
                args=(str(result_file), child_kwargs),
                name=f"etf-paper-{allocation.strategy_id}",
            )
            process.start()

        process.join(timeout=config.strategy_timeout_seconds)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            result = _failed_strategy_result(
                allocation, "TimeoutError", f"strategy exceeded {config.strategy_timeout_seconds}s"
            )
        elif result_file.exists():
            try:
                result = json.loads(result_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                result = _failed_strategy_result(
                    allocation,
                    "IPCDecodeError",
                    f"failed to decode strategy result file: {exc}",
                )
        else:
            result = _failed_strategy_result(
                allocation,
                "ProcessExit",
                f"strategy process exited with code {process.exitcode}",
            )
    if result.get("status") in {"FAILED", "BLOCKED_ACCOUNTING"}:
        error_root = state_root / "errors" / f"trade_date={pd.Timestamp(as_of).date().isoformat()}"
        error_path = error_root / f"strategy_id={allocation.strategy_id}.json"
        error_root.mkdir(parents=True, exist_ok=True)
        if not error_path.exists():
            write_json(error_path, result)
        result["error_artifact"] = str(error_path)
    return result


def _strategy_process_entry(result_file_path: str, kwargs: dict[str, Any]) -> None:
    allocation = kwargs["allocation"]
    worker_fn = kwargs.pop("_worker_fn", None) or _run_one
    try:
        payload = worker_fn(**kwargs)
    except ForwardStateCorruptionError as exc:
        payload = _failed_strategy_result(
            allocation, type(exc).__name__, str(exc), is_accounting_block=True
        )
    except Exception as exc:
        payload = _failed_strategy_result(allocation, type(exc).__name__, str(exc))
    target = Path(result_file_path)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.writing")
    tmp.write_text(json.dumps(payload, default=str), encoding="utf-8")
    os.replace(tmp, target)


def _failed_strategy_result(
    allocation: StrategyAllocation,
    error_type: str,
    message: str,
    *,
    is_accounting_block: bool = False,
) -> dict[str, Any]:
    accounting_block = is_accounting_block or any(
        marker in message.lower()
        for marker in (
            "forward session chain",
            "forward target hash",
            "forward planned_orders hash",
            "forward artifact hash",
            "forward plan reference",
            "accounting invariant",
            "invariant violated",
            "unsettled plan",
            "legacy paper_session",
            "corrupt forward",
            "state references missing forward plan",
            "forward recovery gap conflict",
        )
    )
    return {
        "strategy_id": allocation.strategy_id,
        "version": allocation.version,
        "status": "BLOCKED_ACCOUNTING" if accounting_block else "FAILED",
        "blocks": [
            f"BLOCKED_ACCOUNTING:{message}"
            if accounting_block
            else f"exception:{error_type}:{message}"
        ],
    }


def _run_one(
    *,
    config: DailyPaperConfig,
    allocation: StrategyAllocation,
    provider: ETFDataProvider,
    registry: StrategyRegistry,
    instruments: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    as_of: pd.Timestamp,
    calendar: pd.DatetimeIndex,
    state_root: Path,
    bundle_hash: str,
    registry_hash: str,
) -> dict[str, Any]:
    registered = registry.resolve(allocation.strategy_id, allocation.version)
    profile_path = registered.profile_path(allocation.profile_id)
    if profile_path is None or not profile_path.exists():
        raise FileNotFoundError(
            f"profile not found: {allocation.strategy_id}/{allocation.profile_id}"
        )
    profile = load_profile(
        profile_path,
        strategy_id=allocation.strategy_id,
        strategy_version=allocation.version,
        profile_id=allocation.profile_id,
    )
    blocks: list[str] = []
    required = set(profile.required_datasets)
    required.update(profile.required_history_sessions)
    if allocation.strategy_id in {"etf_momentum_rsrs", "etf_bbi_broad", "etf_industry_rotation"}:
        required.add("etf_market_intraday")
    t_minus_1_datasets = {
        spec.logical_name for spec in _catalog_specs() if spec.known_at_rule == "T_minus_1_close"
    }
    prior_sessions = calendar[calendar < as_of]
    t_minus_1_floor = (
        pd.Timestamp(prior_sessions[-1]).normalize()
        if len(prior_sessions)
        else (as_of - pd.offsets.BDay(1)).normalize()
    )
    for dataset in required:
        frame = frames.get(dataset)
        if frame is None or frame.empty:
            blocks.append(f"missing_dataset:{dataset}")
            continue
        if "trade_date" in frame:
            dates = pd.to_datetime(frame["trade_date"], errors="coerce").dropna()
            min_fresh_date = t_minus_1_floor if dataset in t_minus_1_datasets else as_of
            if dates.empty or dates.max().normalize() < min_fresh_date:
                blocks.append(f"stale_dataset:{dataset}")
            required_sessions = profile.required_history_sessions.get(dataset)
            actual_sessions = int(dates.nunique())
            if required_sessions is not None and actual_sessions < required_sessions:
                blocks.append(
                    f"insufficient_history:{dataset}:{actual_sessions}<{required_sessions}"
                )
    market_frame = frames.get("etf_market_daily")
    if config.evidence_mode in {"official", "automated"} and (
        market_frame is None
        or "known_at" not in market_frame.columns
        or pd.to_datetime(
            market_frame.loc[pd.to_datetime(market_frame["trade_date"]).eq(as_of), "known_at"],
            errors="coerce",
        )
        .dropna()
        .empty
    ):
        blocks.append("known_at_missing")
    universe_id = str(profile.raw.get("universe", ""))
    if config.universe_memberships is None or not config.universe_memberships.exists():
        raise FileNotFoundError("versioned universe membership registry is required")
    definition = load_universe_definition(config.universe_memberships, universe_id)
    membership = build_membership(
        instruments,
        universe_id=universe_id,
        tradable_codes=definition["tradable_codes"],
        signal_only_codes=definition["signal_only_codes"],
        source_evidence_id=definition["source_evidence_id"],
        effective_from=definition["effective_from"],
    )
    membership_hash_value = membership_hash(membership)
    book_root = state_root / "paper"
    state = load_forward_state(book_root, allocation.strategy_id, config.initial_capital)
    current_date = as_of.date().isoformat()
    existing_plan = (
        session_path(book_root, allocation.strategy_id, current_date) / "plan_manifest.json"
    )
    if existing_plan.exists():
        try:
            existing = json.loads(existing_plan.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ForwardStateCorruptionError(
                f"corrupt forward plan manifest: {existing_plan}: {exc}"
            ) from exc
        existing_blocks = list(existing.get("blocks") or [])
        existing_plan_status = str(existing.get("plan_status") or "")
        existing_action = str(existing.get("action") or "")
        return {
            "strategy_id": allocation.strategy_id,
            "version": allocation.version,
            "status": "BLOCKED_DATA" if existing_blocks else "PASS",
            "phase": "IDEMPOTENT",
            "action": existing_action,
            "blocks": existing_blocks,
            "artifact_path": str(existing_plan.parent),
            "health": {
                "plan_status": existing_plan_status,
            },
            "valid_forward_session": bool(
                config.evidence_mode in {"official", "automated"}
                and not existing_blocks
                and existing_action in {"REBALANCE", "HOLD_LAST_TARGET", "LIQUIDATE_TO_CASH"}
            ),
        }

    prices = frames["etf_market_daily"].copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    settlement: dict[str, Any] = {}
    if state.last_plan_date:
        from .runner import synthesize_missing_corporate_actions_from_adj_factor

        resolved_basis = str(getattr(provider, "price_basis", "qfq_legacy") or "qfq_legacy")
        effective_ca = (
            synthesize_missing_corporate_actions_from_adj_factor(
                prices, frames.get("corporate_actions"), price_basis=resolved_basis
            )
            if resolved_basis == "raw_with_adj_factor"
            else frames.get("corporate_actions")
        )
        settlement = _settle_pending_and_recover_gaps(
            config,
            allocation,
            book_root,
            state,
            prices=prices,
            instruments=instruments,
            calendar=calendar,
            as_of=as_of,
            corporate_actions=effective_ca,
        )
        state = load_forward_state(book_root, allocation.strategy_id, config.initial_capital)

    # A signal-data block must not prevent settlement of the previous plan.
    # It creates a HOLD target when one exists, never an implicit liquidation.
    action = "HOLD_LAST_TARGET" if state.last_target_snapshot else "NO_POSITION"
    plan_status = "BLOCKED_SIGNAL" if blocks else "HOLD_NOT_SCHEDULED"
    valid = pd.DataFrame()
    card = __import__("etf_strategy_admission.cards", fromlist=["load_card"]).load_card(
        registered.card_path
    )
    runtime = build_runtime_spec(
        card,
        allocation=allocation.allocation,
        profile_id=allocation.profile_id,
        mode=config.mode,
        profile=profile,
        data_requirements_sha256="",
        strategy_entrypoint=registered.strategy_entrypoint,
    )
    next_session = _next_session(calendar, as_of)
    if next_session is None:
        raise ValueError(f"no next execution session after {as_of.date()}")
    known_at = _known_at(frames, as_of)
    decision_at = _decision_timestamp(
        as_of,
        pd.Timestamp(next_session),
        known_at=known_at,
        timing_version=config.decision_timing_version,
    )
    effective_known_cutoff = min(_shanghai_timestamp(known_at), _shanghai_timestamp(decision_at))
    context = DecisionContext(
        run_id=f"daily_paper_{as_of.date().isoformat()}",
        as_of_date=as_of.date(),
        known_cutoff=effective_known_cutoff,
        decision_at=decision_at,
        effective_from=_execution_window_start(pd.Timestamp(next_session)),
        mode=config.mode,
        data_snapshot_id=bundle_hash,
    )
    cutoff_ts = pd.Timestamp(context.known_cutoff)
    cutoff_utc = (
        cutoff_ts.tz_localize("Asia/Shanghai").tz_convert("UTC")
        if cutoff_ts.tzinfo is None
        else cutoff_ts.tz_convert("UTC")
    )
    bounded: dict[str, pd.DataFrame] = {}
    for name, frame in frames.items():
        if "trade_date" in frame.columns:
            cur = frame.loc[pd.to_datetime(frame["trade_date"]).le(as_of)].copy()
            if "known_at" in cur.columns and not cur.empty:
                known_utc = _to_utc_series(cur["known_at"], default_tz="Asia/Shanghai")
                cur = cur.loc[known_utc.le(cutoff_utc)]
            bounded[name] = cur
        elif "ex_date" in frame.columns:
            cur = frame.loc[pd.to_datetime(frame["ex_date"], errors="coerce").le(as_of)].copy()
            if "known_at" in cur.columns and not cur.empty:
                known_utc = _to_utc_series(cur["known_at"], default_tz="Asia/Shanghai")
                cur = cur.loc[known_utc.le(cutoff_utc)]
            bounded[name] = cur
        else:
            bounded[name] = frame.copy()
    bounded["universe_membership"] = membership
    explicit_price_mode = (
        str(runtime.signal_config.get("price_mode", "")).strip().lower()
        if isinstance(runtime.signal_config, dict)
        else ""
    )
    view_price_mode = (
        explicit_price_mode
        if explicit_price_mode in {"raw", "hfq"}
        else (
            "raw"
            if card.family == "relative_value" or allocation.strategy_id == "etf_premium_discount"
            else "hfq"
        )
    )
    view = StrategyDataView(
        bounded["etf_market_daily"],
        instruments,
        as_of,
        pd.Timestamp(context.known_cutoff),
        _dataset_frames=bounded,
        universe_id=universe_id,
        price_mode=view_price_mode,
    )
    scheduled = _should_rebalance_forward(
        runtime, as_of, state.last_rebalance_date, calendar=calendar
    )
    if not blocks and scheduled:
        as_of_close = (
            bounded["etf_market_daily"]
            .loc[pd.to_datetime(bounded["etf_market_daily"]["trade_date"]).eq(as_of)]
            .set_index("security_code")["close"]
            .to_dict()
        )
        last_valid_close = (
            bounded["etf_market_daily"]
            .dropna(subset=["close"])
            .sort_values("trade_date")
            .groupby("security_code")["close"]
            .last()
            .to_dict()
        )

        def _safe_px(sec_code: str) -> float:
            raw_px = as_of_close.get(sec_code)
            if (
                raw_px is not None
                and pd.notna(raw_px)
                and math.isfinite(float(raw_px))
                and float(raw_px) > 0
            ):
                return float(raw_px)
            fb_px = last_valid_close.get(sec_code, 0.0)
            if pd.notna(fb_px) and math.isfinite(float(fb_px)) and float(fb_px) > 0:
                return float(fb_px)
            return 0.0

        mv_by_code = {
            code: float(sh) * _safe_px(code) for code, sh in state.holdings.items() if float(sh) > 0
        }
        est_nav = float(state.cash) + sum(mv_by_code.values())
        peak_nav = max(
            float(state.peak_nav or 0.0),
            float(state.nav),
            est_nav,
            config.initial_capital,
        )
        pos_views: dict[str, PositionSnapshot] = {}
        for code, sh in state.holdings.items():
            if float(sh) <= 0:
                continue
            px = _safe_px(code)
            raw_avg = state.avg_costs.get(code, px)
            avg_cost = (
                float(raw_avg)
                if raw_avg is not None and math.isfinite(float(raw_avg)) and float(raw_avg) > 0
                else px
            )
            raw_peak = state.peak_prices.get(code, px)
            peak_val = (
                float(raw_peak)
                if raw_peak is not None and math.isfinite(float(raw_peak)) and float(raw_peak) > 0
                else px
            )
            peak_px = max(peak_val, px)
            unrealized = (px / avg_cost - 1.0) if avg_cost > 0 and px > 0 else 0.0
            pos_views[code] = PositionSnapshot(
                code=code,
                shares=float(sh),
                avg_cost=avg_cost,
                market_value=mv_by_code.get(code, 0.0),
                weight=mv_by_code.get(code, 0.0) / est_nav if est_nav > 0 else 0.0,
                holding_sessions=int(state.holding_sessions.get(code, 0)),
                peak_price_since_entry=peak_px,
                unrealized_return=unrealized,
                locked_shares=0.0,
            )
        p_state = PortfolioStateView(
            as_of_date=as_of.date(),
            nav=est_nav,
            cash=float(state.cash),
            peak_nav=peak_nav,
            current_drawdown=min(0.0, est_nav / peak_nav - 1.0) if peak_nav > 0 else 0.0,
            positions=pos_views,
        )
        result = _evaluate_strategy(
            registered.strategy,
            StrategyRequest(
                runtime=runtime,
                context=context,
                data=view,
                trigger="schedule",
                portfolio_state=p_state,
            ),
        )
        if result.status == "DATA_BLOCKED":
            reason_codes = (
                tuple(result.reason_codes) if result.reason_codes else ("STRATEGY_DATA_BLOCKED",)
            )
            blocks.extend(f"strategy_data_blocked:{code}" for code in reason_codes)
            action = "HOLD_LAST_TARGET" if state.last_target_snapshot else "NO_POSITION"
            plan_status = "BLOCKED_SIGNAL"
        else:
            validation = validate_intents(
                result.intents,
                runtime=runtime,
                context=context,
                instruments=view.universe(),
                cash_target_weight=(
                    result.snapshot.cash_target_weight
                    if result.status == "READY" and result.snapshot is not None
                    else None
                ),
                hard_risk_blocks=config.hard_risk_blocks,
            )
            if not validation.rejected.empty:
                rule_ids = sorted(set(validation.rejected["rule_id"].astype(str)))
                blocks.extend(f"intent_rejected:{rule_id}" for rule_id in rule_ids)
            if getattr(validation, "status", "READY") == "DATA_BLOCKED" and not blocks:
                blocks.append("intent_validation:DATA_BLOCKED")
            if (
                allocation.strategy_id == "etf_momentum_r2"
                and allocation.profile_id == "jk2bt_v1"
                and not validation.valid.empty
                and (
                    pd.to_numeric(validation.valid["target_weight"], errors="coerce") > 0.5 + 1e-12
                ).any()
            ):
                blocks.append("R2_WEIGHT_ABOVE_0_5_JK2BT_V1")
            if blocks:
                action = "HOLD_LAST_TARGET" if state.last_target_snapshot else "NO_POSITION"
                plan_status = "BLOCKED_SIGNAL"
            elif result.status == "NO_REBALANCE":
                action = "HOLD_LAST_TARGET" if state.last_target_snapshot else "NO_POSITION"
                plan_status = "NO_REBALANCE_HOLD"
            else:
                has_positive_weights = False
                if not validation.valid.empty and "target_weight" in validation.valid.columns:
                    weights_num = pd.to_numeric(
                        validation.valid["target_weight"], errors="coerce"
                    ).fillna(0.0)
                    if "exposure_multiplier" in validation.valid.columns:
                        exp_num = pd.to_numeric(
                            validation.valid["exposure_multiplier"], errors="coerce"
                        ).fillna(1.0)
                        weights_num = weights_num * exp_num
                    has_positive_weights = bool((weights_num > 1e-12).any())
                if has_positive_weights:
                    valid = validation.valid
                    action = "REBALANCE"
                    plan_status = "READY"
                elif (
                    result.snapshot is not None and result.snapshot.is_full_snapshot
                ) or not validation.valid.empty:
                    # Explicit full-snapshot cash intent (or explicit all-zero weights)
                    # cleanly liquidates holdings to cash instead of treating as no-signal.
                    valid = pd.DataFrame()
                    action = "LIQUIDATE_TO_CASH" if state.holdings else "NO_POSITION"
                    plan_status = "READY"
                else:
                    # Ambiguous empty/no-signal without a full snapshot is never an
                    # implicit liquidation instruction.
                    action = "HOLD_LAST_TARGET" if state.last_target_snapshot else "NO_POSITION"
                    plan_status = "EMPTY_SIGNAL_HOLD"
    elif not blocks and not scheduled:
        plan_status = "NOT_SCHEDULED"

    carried = _load_last_target(book_root, allocation.strategy_id, state)
    if action == "HOLD_LAST_TARGET" and carried.empty:
        action = "NO_POSITION"
    target = valid if action == "REBALANCE" else carried
    planned = _build_simulated_target_orders(
        target if action == "REBALANCE" else pd.DataFrame(),
        prices=prices,
        as_of=as_of,
        state=state,
        scenario=config.scenario,
    )
    session_dir = write_forward_plan_v4(
        book_root,
        trade_date=current_date,
        expected_execution_date=pd.Timestamp(next_session).date().isoformat(),
        strategy_id=allocation.strategy_id,
        strategy_version=allocation.version,
        action=action,
        plan_status=plan_status,
        intent=valid,
        carried_target=carried,
        planned_orders=planned,
        config_sha256=sha256_json(
            {
                "strategy": allocation.strategy_id,
                "profile": profile.sha256,
                "capital": config.initial_capital,
                "decision_timing_version": config.decision_timing_version,
            }
        ),
        data_bundle_sha256=bundle_hash,
        data_policy_id=_artifact_id(config.data_policy),
        evidence_set_id=config.evidence_set_id,
        freeze_id=_eligibility_freeze_id(
            allocation.forward_eligibility or config.forward_eligibility
        ),
        release_sha256=config.release_sha256,
        known_at=context.known_cutoff.isoformat(),
        decision_at=context.decision_at.isoformat(),
        decision_timing_version=config.decision_timing_version,
        execution_window_start=context.effective_from.isoformat(),
        previous_settlement_sha256=state.last_settlement_sha256,
        evidence_class=config.evidence_mode,
        blocks=blocks,
    )
    status = "PASS" if not blocks else "BLOCKED_DATA"
    health = {
        "data_freshness": "PASS"
        if not any(code.startswith("stale_dataset:") for code in blocks)
        else "BLOCK",
        "pit_status": "PASS"
        if not any("PIT" in code or "future" in code for code in blocks)
        else "BLOCK",
        "plan_status": plan_status,
        "settlement_status": "T1_SETTLED" if settlement else "PENDING",
        "rebalance_expected": bool(scheduled),
        "rebalance_actual": action == "REBALANCE",
        "target_rows": int(len(target)),
    }
    return {
        "strategy_id": allocation.strategy_id,
        "version": allocation.version,
        "status": status,
        "phase": "T_PLANNED",
        "action": action,
        "blocks": blocks,
        "membership_sha256": membership_hash_value,
        "intent_rows": len(valid),
        "artifact_path": str(session_dir),
        "health": health,
        "incident_codes": list(blocks),
        "valid_forward_session": bool(
            config.evidence_mode in {"official", "automated"}
            and not blocks
            and action in {"REBALANCE", "HOLD_LAST_TARGET", "LIQUIDATE_TO_CASH"}
        ),
        **settlement,
    }


def _next_session(calendar: pd.DatetimeIndex, date: pd.Timestamp) -> pd.Timestamp | None:
    later = calendar[calendar > pd.Timestamp(date)]
    return pd.Timestamp(later[0]) if len(later) else None


def _execution_window_start(session: pd.Timestamp) -> Any:
    value = pd.Timestamp(session)
    if value.tzinfo is None:
        value = value.tz_localize("Asia/Shanghai")
    else:
        value = value.tz_convert("Asia/Shanghai")
    return value.replace(hour=9, minute=30, second=0, microsecond=0).to_pydatetime()


def _decision_timestamp(
    as_of: pd.Timestamp,
    next_session: pd.Timestamp,
    *,
    known_at: pd.Timestamp,
    timing_version: str,
) -> Any:
    """Derive a versioned decision time that never precedes its data cutoff."""
    now = pd.Timestamp.now(tz="Asia/Shanghai")
    as_of_local = _shanghai_timestamp(as_of)
    execution = pd.Timestamp(_execution_window_start(next_session))
    if timing_version == POST_BUNDLE_KNOWN_AT_TIMING_VERSION:
        decision = _shanghai_timestamp(known_at)
        if decision >= execution:
            # Catch-up / delayed refresh can stamp known_at after the next open.
            # Reconstruct a valid post-close decision on as_of instead of failing.
            decision = as_of_local.replace(hour=15, minute=5, second=0, microsecond=0)
    elif timing_version == LEGACY_DECISION_TIMING_VERSION:
        decision = (
            now
            if now.normalize() == as_of_local.normalize() and now < execution
            else as_of_local.replace(hour=16, minute=1, second=0, microsecond=0)
        )
    else:
        raise ValueError(f"unsupported decision timing version: {timing_version}")
    if decision >= execution:
        raise ValueError(
            "decision timestamp must precede the next execution window: "
            f"decision={decision.isoformat()} execution={execution.isoformat()}"
        )
    return decision.to_pydatetime()


def _shanghai_timestamp(value: object) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    return (
        timestamp.tz_localize("Asia/Shanghai")
        if timestamp.tzinfo is None
        else timestamp.tz_convert("Asia/Shanghai")
    )


def _known_at(frames: dict[str, pd.DataFrame], as_of: pd.Timestamp) -> pd.Timestamp:
    """Use an explicit provider timestamp when available, never midnight by default."""
    frame = frames.get("etf_market_daily")
    if frame is not None and "known_at" in frame.columns:
        raw_values = frame.loc[pd.to_datetime(frame["trade_date"]).eq(as_of), "known_at"]
        values = _to_utc_series(raw_values, default_tz="Asia/Shanghai").dropna()
        if not values.empty:
            return pd.Timestamp(values.max()).tz_convert("Asia/Shanghai")
    value = pd.Timestamp(as_of)
    if value.tzinfo is None:
        value = value.tz_localize("Asia/Shanghai")
    else:
        value = value.tz_convert("Asia/Shanghai")
    value = value.replace(hour=16, minute=0, second=0, microsecond=0)
    return value


def _artifact_id(path: Path | None) -> str:
    if path is None or not path.exists():
        return ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return str(raw.get("policy_id", raw.get("eligibility_id", "")))
    except (OSError, json.JSONDecodeError):
        return ""


def _resolve_json_artifact(path: Path, filename: str) -> Path:
    """Resolve one explicitly selected immutable artifact, never ``latest``."""
    if path.is_file():
        if path.name == "latest" or "latest" in path.parts:
            raise ValueError("latest is not allowed as an official artifact input")
        return path
    if not path.is_dir():
        return path
    candidates = sorted(path.glob(f"*_id=*/{filename}"))
    if len(candidates) != 1:
        raise ValueError(
            f"artifact directory must resolve to exactly one {filename}; found {len(candidates)}"
        )
    if "latest" in candidates[0].parts:
        raise ValueError("latest is not allowed as an official artifact input")
    return candidates[0]


def _eligibility_freeze_id(path: Path | None) -> str:
    if path is None or not path.exists():
        return ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return str(raw.get("freeze_id", ""))
    except (OSError, json.JSONDecodeError):
        return ""


def _load_last_target(book_root: Path, strategy_id: str, state: ForwardState) -> pd.DataFrame:
    if not state.last_rebalance_date:
        return pd.DataFrame()
    session = session_path(book_root, strategy_id, state.last_rebalance_date)
    if not (session / "settlement_manifest.json").exists():
        return pd.DataFrame()
    return read_forward_target(session)


def _build_simulated_target_orders(
    target: pd.DataFrame,
    *,
    prices: pd.DataFrame,
    as_of: pd.Timestamp,
    state: ForwardState,
    scenario: ExecutionScenario,
) -> pd.DataFrame:
    """Create T-close target-notional estimates, never broker share orders."""
    columns = [
        "security_code",
        "target_weight",
        "t_close_nav",
        "t_close_reference_price",
        "estimated_target_notional",
        "estimated_requested_notional",
        "order_semantics",
        "execution_policy_id",
        "execution_policy_version",
    ]
    if target.empty:
        return pd.DataFrame(columns=columns)
    bounded_prices = prices.loc[prices["trade_date"].le(as_of)]
    close = bounded_prices.loc[bounded_prices["trade_date"].eq(as_of)].set_index("security_code")[
        "close"
    ]
    last_valid_close = (
        bounded_prices.dropna(subset=["close"])
        .sort_values("trade_date")
        .groupby("security_code")["close"]
        .last()
        .to_dict()
    )

    def _safe_close(sec_code: str) -> float:
        raw_px = close.get(sec_code)
        if (
            raw_px is not None
            and pd.notna(raw_px)
            and math.isfinite(float(raw_px))
            and float(raw_px) > 0
        ):
            return float(raw_px)
        fb_px = last_valid_close.get(sec_code, 0.0)
        if pd.notna(fb_px) and math.isfinite(float(fb_px)) and float(fb_px) > 0:
            return float(fb_px)
        return 0.0

    nav_t = float(state.cash) + sum(
        float(shares) * _safe_close(code) for code, shares in state.holdings.items()
    )
    if not math.isfinite(nav_t) or nav_t <= 0:
        nav_t = float(state.nav)
    rows: list[dict[str, Any]] = []
    for row in target.itertuples(index=False):
        code = str(getattr(row, "security_code"))
        weight = float(getattr(row, "target_weight")) * float(
            getattr(row, "exposure_multiplier", 1.0)
        )
        price = _safe_close(code)
        current_notional = float(state.holdings.get(code, 0.0)) * price
        target_notional = nav_t * weight
        rows.append(
            {
                "security_code": code,
                "target_weight": weight,
                "t_close_nav": nav_t,
                "t_close_reference_price": price,
                "estimated_target_notional": target_notional,
                "estimated_requested_notional": target_notional - current_notional,
                "order_semantics": "SIMULATED_TARGET_NOTIONAL",
                "execution_policy_id": scenario.policy_id,
                "execution_policy_version": scenario.policy_version,
            }
        )
    return pd.DataFrame(rows, columns=columns)


def _should_rebalance_forward(
    runtime: Any,
    as_of: pd.Timestamp,
    previous: str | None,
    *,
    calendar: pd.DatetimeIndex | None = None,
) -> bool:
    previous_date = pd.Timestamp(previous) if previous else None
    return _should_rebalance(runtime, pd.Timestamp(as_of), previous_date, calendar=calendar)


def _settle_pending_and_recover_gaps(
    config: DailyPaperConfig,
    allocation: StrategyAllocation,
    root: Path,
    state: ForwardState,
    *,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    calendar: pd.DatetimeIndex,
    as_of: pd.Timestamp,
    corporate_actions: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Settle pending plans in order and materialize missed dates as HOLD sessions."""
    metrics: dict[str, Any] = {}
    current = state
    while current.last_plan_date:
        plan_date = pd.Timestamp(current.last_plan_date)
        plan_session = session_path(root, allocation.strategy_id, plan_date.date().isoformat())
        plan_path = plan_session / "plan_manifest.json"
        if not plan_path.exists():
            raise ForwardStateCorruptionError(
                f"state references missing forward plan: {plan_session}"
            )
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ForwardStateCorruptionError(
                f"corrupt forward plan manifest: {plan_path}: {exc}"
            ) from exc
        expected = pd.Timestamp(plan["expected_execution_date"])
        settlement_path = plan_session / "settlement_manifest.json"
        if expected > as_of:
            break
        if not settlement_path.exists():
            metrics = _settle_one_v4(
                config,
                allocation,
                root,
                current,
                plan_session=plan_session,
                settlement_date=expected,
                processing_session=as_of,
                prices=prices,
                instruments=instruments,
                corporate_actions=corporate_actions,
            )
            current = load_forward_state(root, allocation.strategy_id, config.initial_capital)
        if expected >= as_of:
            break
        # The controller did not run after this settlement date.  Create a
        # recovery-only HOLD plan for the next missing trading date.  It never
        # calls the strategy and is excluded from official forward counts.
        missing_plan_date = expected
        next_execution = _next_session(calendar, missing_plan_date)
        if next_execution is None or next_execution > as_of:
            break
        missing_path = session_path(
            root, allocation.strategy_id, missing_plan_date.date().isoformat()
        )
        if not (missing_path / "plan_manifest.json").exists():
            carried = _load_last_target(root, allocation.strategy_id, current)
            action = "HOLD_LAST_TARGET" if not carried.empty else "NO_POSITION"
            write_forward_plan_v4(
                root,
                trade_date=missing_plan_date.date().isoformat(),
                expected_execution_date=next_execution.date().isoformat(),
                strategy_id=allocation.strategy_id,
                strategy_version=allocation.version,
                action=action,
                plan_status="MISSED_FORWARD_SESSION",
                intent=pd.DataFrame(),
                carried_target=carried,
                planned_orders=pd.DataFrame(columns=["security_code", "target_weight"]),
                config_sha256=sha256_json({"recovery": True, "strategy": allocation.strategy_id}),
                data_bundle_sha256="recovery",
                data_policy_id="",
                evidence_set_id="",
                freeze_id="",
                release_sha256=config.release_sha256,
                known_at="",
                decision_at="",
                decision_timing_version=config.decision_timing_version,
                execution_window_start="",
                previous_settlement_sha256=current.last_settlement_sha256,
                evidence_class="engineering",
                blocks=["MISSED_FORWARD_SESSION"],
            )
            current = load_forward_state(root, allocation.strategy_id, config.initial_capital)
        else:
            raise ForwardStateCorruptionError(
                f"forward recovery gap conflict: existing plan at {missing_path} "
                "is not tracked in state"
            )
    return metrics


def _settle_one_v4(
    config: DailyPaperConfig,
    allocation: StrategyAllocation,
    root: Path,
    state: ForwardState,
    *,
    plan_session: Path,
    settlement_date: pd.Timestamp,
    processing_session: pd.Timestamp | None = None,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    corporate_actions: pd.DataFrame | None = None,
) -> dict[str, Any]:
    plan = json.loads((plan_session / "plan_manifest.json").read_text(encoding="utf-8"))
    planned_date = pd.Timestamp(plan["plan_date"])
    target_frame = read_forward_target(plan_session)
    target = {
        str(row.security_code): float(row.target_weight)
        * float(getattr(row, "exposure_multiplier", 1.0))
        for row in target_frame.itertuples()
    }
    current_bars = prices.loc[prices["trade_date"].eq(planned_date)].copy()
    execution_bars = prices.loc[prices["trade_date"].eq(settlement_date)].copy()
    if current_bars.empty or execution_bars.empty:
        raise ValueError(
            f"settlement bars missing for {planned_date.date()} -> {settlement_date.date()}"
        )
    if not {"open", "close"}.issubset(current_bars.columns) or not {
        "open",
        "close",
    }.issubset(execution_bars.columns):
        raise ValueError("BLOCKED_CORE_MARKET_DATA: open and close are required for settlement")
    open_prices = execution_bars.set_index("security_code")["open"].to_dict()
    close_prices = execution_bars.set_index("security_code")["close"].to_dict()
    if state.holdings and not target and plan.get("action") == "NO_POSITION":
        raise ValueError("NO_POSITION cannot clear non-empty holdings")

    # Recover pre-session last_prices from historical closes (< settlement_date) so
    # corporate actions adjust them first and suspended / zero-price bars fall back
    # cleanly without crashing or collapsing NAV to zero.
    hist_prices = prices.loc[prices["trade_date"].lt(settlement_date)]
    historical_last_prices: dict[str, float] = {}
    if not hist_prices.empty and "close" in hist_prices.columns:
        valid_hist = hist_prices.copy()
        valid_hist["_close_num"] = pd.to_numeric(valid_hist["close"], errors="coerce")
        valid_hist = valid_hist.loc[
            valid_hist["_close_num"].gt(0) & valid_hist["_close_num"].notna()
        ]
        if not valid_hist.empty:
            for sec_code, px in (
                valid_hist.sort_values("trade_date")
                .groupby("security_code")["_close_num"]
                .last()
                .items()
            ):
                px_val = float(px)
                if math.isfinite(px_val) and px_val > 0:
                    historical_last_prices[str(sec_code)] = px_val

    account = TargetWeightAccount(
        capital_base=config.initial_capital,
        cash=state.cash,
        holdings=dict(state.holdings),
        last_prices=dict(historical_last_prices),
        previous_nav=state.nav,
        avg_costs=dict(state.avg_costs),
        holding_sessions=dict(state.holding_sessions),
        peak_prices=dict(state.peak_prices),
        peak_nav=state.peak_nav,
    )
    account.on_session_start()
    account.apply_corporate_actions(settlement_date, corporate_actions)
    account.apply_delistings(settlement_date, instruments, open_prices)
    for sec_code, raw_open in open_prices.items():
        if raw_open is not None and pd.notna(raw_open):
            px_open = float(raw_open)
            if math.isfinite(px_open) and px_open > 0:
                account.last_prices[str(sec_code)] = px_open

    required_open_codes = set(account.holdings) | set(target)
    effective_open_prices = {
        str(code): account.effective_price(str(code), open_prices)
        for code in (required_open_codes | set(open_prices))
    }
    missing_open = sorted(
        code for code in required_open_codes if effective_open_prices.get(code, 0.0) <= 0
    )
    if missing_open:
        raise ValueError(f"BLOCKED_CORE_MARKET_DATA: missing T+1 open for {missing_open}")

    pretrade_nav_open = float(account.cash or 0.0) + sum(
        shares * effective_open_prices[code] for code, shares in account.holdings.items()
    )
    plan_action = str(plan.get("action") or "")
    plan_status = str(plan.get("plan_status") or "")
    should_execute = (plan_action == "REBALANCE" and plan_status in {"READY", "CAPPED"}) or (
        plan_action == "LIQUIDATE_TO_CASH"
        and plan_status in {"READY", "CAPPED", "LIQUIDATE_TO_CASH"}
    )
    if not should_execute:
        exec_records = pd.DataFrame()
        total_fees = 0.0
        filled_notional = 0.0
    else:
        result = execute_rebalance(
            run_id=f"forward_{settlement_date.date().isoformat()}",
            strategy_id=allocation.strategy_id,
            strategy_version=allocation.version,
            intent_id=str(
                plan.get("intent_id") or plan.get("carried_intent_id") or plan["session_id"]
            ),
            trade_date=settlement_date,
            current_prices=effective_open_prices,
            execution_bars=execution_bars,
            target_weights=target,
            current_holdings=account.holdings,
            cash=float(account.cash or 0.0),
            scenario=config.scenario,
            nav=pretrade_nav_open,
            instrument_master=instruments,
        )
        account.apply_execution(
            result.records, result.cash_after, result.holdings_after, instrument_master=instruments
        )
        exec_records = result.records
        total_fees = float(result.total_fees)
        filled_notional = float(result.total_filled_notional)
    row = account.close_day(settlement_date, close_prices, target, exec_records, total_fees)
    daily = account.daily_pnl()
    settle_forward_plan_v4(
        root,
        planned_date=planned_date.date().isoformat(),
        settlement_date=settlement_date.date().isoformat(),
        strategy_id=allocation.strategy_id,
        execution=exec_records,
        holdings=account.holdings_frame(),
        cash=account.cash_frame(),
        daily_pnl=daily,
        operational_timeliness=(
            "ON_TIME"
            if planned_date < settlement_date
            and (processing_session is None or processing_session == settlement_date)
            else "LATE_SETTLEMENT"
        ),
        corporate_actions=corporate_actions,
    )
    nav_value = float(str(row["nav"]))
    nav_open_value = float(str(row["nav_open"]))
    return {
        "settlement_date": settlement_date.date().isoformat(),
        "nav": nav_value,
        "daily_pnl": nav_value - nav_open_value,
        "pretrade_nav_open": pretrade_nav_open,
        "cash": float(account.cash or 0.0),
        "fees": total_fees,
        "slippage": float(exec_records["slippage_cost"].sum())
        if not exec_records.empty and "slippage_cost" in exec_records.columns
        else 0.0,
        "filled_notional": filled_notional,
        "fill_ratio": float(str(row["fill_ratio"])),
        "target_drift": float(str(row["actual_target_drift"])),
        "settlement_artifact_path": str(plan_session),
    }


def _catalog_specs() -> tuple[DatasetSpec, ...]:
    t_close_names = (
        "etf_nav_iopv",
        "etf_market_intraday",
        "index_market_daily",
        "regime_daily",
        "industry_membership",
        "cross_border_calendar",
        "corporate_actions",
    )
    t_minus_1_names = (
        "macro_bond_yield",
        "index_valuation",
        "macro_fx_usdcny",
        "etf_share_flow",
        "etf_nav_premium",
        "etf_option_iv_surface",
    )
    return tuple(
        [DatasetSpec(name, f"{name}/1.0", "T_close", optional=True) for name in t_close_names]
        + [
            DatasetSpec(name, f"{name}/1.0", "T_minus_1_close", optional=True)
            for name in t_minus_1_names
        ]
    )


def _ensure_book_config(
    state_root: Path,
    config: DailyPaperConfig,
    *,
    book_strategies: tuple[StrategyAllocation, ...] | None = None,
) -> None:
    path = state_root / "paper_book_config.json"
    strategies = book_strategies if book_strategies is not None else config.strategies
    payload = {
        "schema_version": "paper_book_config/2.0",
        "book_id": config.book_id,
        "session_schema_version": "paper_session/4.0",
        "state_schema_version": "paper_book_state/3.0",
        "initial_capital": config.initial_capital,
        "account_isolation": "one_account_per_strategy",
        "strategies": [
            {"strategy_id": row.strategy_id, "strategy_version": row.version} for row in strategies
        ],
    }
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing != payload:
            raise ValueError(f"paper book config conflict: {path}")
        return
    write_json(path, payload)


def _write_terminal_job(
    state_root: Path,
    report_dir: Path,
    *,
    date: str,
    status: str,
    reason: str,
    config: DailyPaperConfig,
    latest_data_date: str,
    calendar_sha256: str,
) -> dict[str, Any]:
    release_token = config.release_sha256[:12] or "workspace"
    job_id = f"daily_paper_{status.lower()}_{date}_{release_token}"
    job_root = state_root / "jobs" / f"job_id={job_id}"
    manifest_path = job_root / "manifest.json"
    if manifest_path.exists():
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    payload = {
        "schema_version": "daily_paper_job/1.0",
        "job_id": job_id,
        "trade_date": date,
        "status": status,
        "reason": reason,
        "data_latest_date": latest_data_date,
        "calendar_id": calendar_id(),
        "calendar_sha256": calendar_sha256,
        "release_id": config.release_id,
        "release_sha256": config.release_sha256,
        "strategies": [],
    }
    _atomic_publish_job_manifest(job_root, payload)
    from .daily_report import render_daily_report

    render_daily_report(manifest_path, report_dir)
    return payload


def _materialize_initial_forward_recovery(
    config: DailyPaperConfig,
    book_root: Path,
    plan_date: pd.Timestamp,
    execution_date: pd.Timestamp | None,
    *,
    strategy_id: str = "etf_momentum_return",
    strategy_version: str = "v2",
) -> None:
    """Record a missed first date without counting it as official evidence."""
    if execution_date is None:
        raise ValueError("no execution session available for initial recovery")
    session = session_path(book_root, strategy_id, plan_date.date().isoformat())
    if (session / "plan_manifest.json").exists():
        return
    write_forward_plan_v4(
        book_root,
        trade_date=plan_date.date().isoformat(),
        expected_execution_date=execution_date.date().isoformat(),
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        action="NO_POSITION",
        plan_status="MISSED_FORWARD_SESSION",
        intent=pd.DataFrame(),
        carried_target=pd.DataFrame(columns=["security_code", "target_weight"]),
        planned_orders=pd.DataFrame(columns=["security_code", "target_weight"]),
        config_sha256=sha256_json(
            {"recovery": True, "strategy": strategy_id, "version": strategy_version}
        ),
        data_bundle_sha256="recovery",
        data_policy_id="",
        evidence_set_id="",
        freeze_id="",
        release_sha256=config.release_sha256,
        known_at="",
        decision_at="",
        decision_timing_version=config.decision_timing_version,
        execution_window_start="",
        previous_settlement_sha256=None,
        evidence_class="engineering",
        blocks=["MISSED_FORWARD_SESSION"],
    )


def _run_portfolio_layer(
    *,
    config: DailyPaperConfig,
    policy_path: Path,
    strategy_results: list[dict[str, Any]],
    instruments: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    as_of: pd.Timestamp,
    calendar: pd.DatetimeIndex,
    state_root: Path,
    bundle_hash: str,
    registry_hash: str,
    price_basis: str = "qfq_legacy",
) -> dict[str, Any]:
    """Aggregate strategy intents via PortfolioAllocator and maintain net portfolio book (WP3)."""
    policy = load_portfolio_policy(policy_path)
    enabled_pairs = {(s.strategy_id, s.version) for s in config.strategies if s.enabled}
    missing_policy_strategies = [
        f"{spec.strategy_id}/{spec.version}"
        for spec in policy.strategy_weights
        if (spec.strategy_id, spec.version) not in enabled_pairs
    ]
    if missing_policy_strategies:
        raise ValueError(
            "portfolio_policy references strategies missing or disabled in DailyPaperConfig: "
            f"{missing_policy_strategies}"
        )
    allocator = PortfolioAllocator(policy)
    portfolio_book_root = state_root / "portfolio"
    portfolio_book_root.mkdir(parents=True, exist_ok=True)
    portfolio_id = policy.portfolio_id
    policy_sha = sha256_file(policy_path)
    pbc_path = portfolio_book_root / "portfolio_book_config.json"
    if not pbc_path.exists():
        write_json(
            pbc_path,
            {
                "schema_version": "portfolio_book_config/3.0",
                "portfolio_id": portfolio_id,
                "portfolio_policy_sha256": policy_sha,
                "allocation_mode": policy.allocation_mode,
                "breach_policy": policy.breach_policy,
            },
        )
    trade_date_str = as_of.date().isoformat()
    prices = frames["etf_market_daily"].copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])

    state = load_forward_state(portfolio_book_root, portfolio_id, config.initial_capital)
    portfolio_alloc = StrategyAllocation(
        strategy_id=portfolio_id,
        version="portfolio_v1",
        allocation=1.0,
        profile_id=policy.allocation_mode,
        required=True,
    )
    settlement: dict[str, Any] = {}
    if state.last_plan_date:
        from .runner import synthesize_missing_corporate_actions_from_adj_factor

        effective_pf_ca = (
            synthesize_missing_corporate_actions_from_adj_factor(
                prices, frames.get("corporate_actions"), price_basis=price_basis
            )
            if price_basis == "raw_with_adj_factor"
            else frames.get("corporate_actions")
        )
        settlement = _settle_pending_and_recover_gaps(
            config,
            portfolio_alloc,
            portfolio_book_root,
            state,
            prices=prices,
            instruments=instruments,
            calendar=calendar,
            as_of=as_of,
            corporate_actions=effective_pf_ca,
        )
        state = load_forward_state(portfolio_book_root, portfolio_id, config.initial_capital)

    policy_pairs = {(spec.strategy_id, spec.version) for spec in policy.strategy_weights}
    strategy_targets: dict[tuple[str, str], dict[str, float]] = {}
    failed_sub_strategies: list[str] = []
    bad_statuses = {
        "FAILED",
        "BLOCKED_DATA",
        "BLOCKED_SIGNAL",
        "BLOCKED_ACCOUNTING",
        "TIMED_OUT",
        "DATA_BLOCKED",
    }
    for row in strategy_results:
        sid = str(row.get("strategy_id", ""))
        ver = str(row.get("version", ""))
        if (sid, ver) not in policy_pairs:
            continue
        status_str = str(row.get("status", "")).upper()
        artifact_raw = row.get("artifact_path")
        if status_str in bad_statuses or not artifact_raw:
            failed_sub_strategies.append(f"SUBSTRATEGY_FAILED:{sid}/{ver}")
            continue
        session_dir = Path(str(artifact_raw))
        if not (
            (session_dir / "target_portfolio_intent.parquet").exists()
            or (session_dir / "carried_target_portfolio_intent.parquet").exists()
        ):
            failed_sub_strategies.append(f"SUBSTRATEGY_FAILED:{sid}/{ver}")
            continue
        target_df = read_forward_target(session_dir)
        if target_df.empty:
            continue
        weights: dict[str, float] = {}
        for item in target_df.itertuples():
            code = str(item.security_code)
            w = float(item.target_weight) * float(getattr(item, "exposure_multiplier", 1.0))
            if w > 0:
                weights[code] = weights.get(code, 0.0) + w
        strategy_targets[(sid, ver)] = weights

    if failed_sub_strategies:
        # ADR-018 Fail-Closed: any policy sub-strategy failure freezes the portfolio at its
        # last recorded target (HOLD_LAST_TARGET) or NO_POSITION, never silently liquidating.
        prev_target_weights: dict[str, float] = {}
        fallback_date = state.last_rebalance_date or state.last_plan_date
        if fallback_date:
            prev_session = session_path(portfolio_book_root, portfolio_id, fallback_date)
            if (prev_session / "plan_manifest.json").exists():
                prev_df = read_forward_target(prev_session)
                for item in prev_df.itertuples():
                    code = str(item.security_code)
                    w = float(item.target_weight) * float(getattr(item, "exposure_multiplier", 1.0))
                    if w > 0:
                        prev_target_weights[code] = prev_target_weights.get(code, 0.0) + w
        from .portfolio.aggregator import PortfolioAggregationResult

        aggregation = PortfolioAggregationResult(
            portfolio_id=portfolio_id,
            status="BLOCKED_SUBSTRATEGY",
            raw_weights=dict(prev_target_weights),
            target_weights=dict(prev_target_weights),
            cash_weight=max(0.0, 1.0 - sum(prev_target_weights.values())),
            attribution_by_code={},
            breaches=(),
            post_cap_attribution_by_code={},
        )
    else:
        from .portfolio.aggregator import _coerce_bool

        overlay_cfg = policy.vol_target_overlay or {}
        use_vol_overlay = _coerce_bool(overlay_cfg.get("enabled", False))
        use_meta_weights = policy.allocation_mode in {"hrp", "inv_vol"}

        realized_ann_vol: float | None = None
        if use_vol_overlay:
            raw_vlb = overlay_cfg.get("vol_lookback", overlay_cfg.get("lookback", 20))
            vol_lookback = max(2, int(raw_vlb)) if isinstance(raw_vlb, (int, float, str)) else 20
            try:
                port_pnl = load_forward_daily_pnl(
                    portfolio_book_root,
                    portfolio_id,
                    capital_base=config.initial_capital,
                )
            except Exception:
                port_pnl = pd.DataFrame()
            if (
                not port_pnl.empty
                and "trade_date" in port_pnl.columns
                and "nav" in port_pnl.columns
            ):
                td_series = pd.to_datetime(port_pnl["trade_date"], errors="coerce")
                nav_series = pd.to_numeric(port_pnl["nav"], errors="coerce")
                pit_mask = (
                    td_series.notna() & td_series.lt(as_of) & nav_series.notna() & nav_series.gt(0)
                )
                pit_df = (
                    pd.DataFrame({"trade_date": td_series[pit_mask], "nav": nav_series[pit_mask]})
                    .sort_values("trade_date")
                    .drop_duplicates(subset=["trade_date"], keep="last")
                )
                if len(pit_df) >= 3:
                    rets = pit_df["nav"].pct_change().dropna().tail(vol_lookback)
                    if len(rets) >= 2:
                        vol_val = float(rets.std(ddof=1) * math.sqrt(243.0))
                        if math.isfinite(vol_val) and vol_val > 0.0:
                            realized_ann_vol = vol_val

        strategy_returns_pit: pd.DataFrame | None = None
        if use_meta_weights:
            meta_cfg = policy.meta_weighting or {}
            raw_mlb = meta_cfg.get("lookback", 60)
            meta_lookback = max(5, int(raw_mlb)) if isinstance(raw_mlb, (int, float, str)) else 60
            paper_book_root = state_root / "paper"
            ret_cols: dict[tuple[str, str], pd.Series] = {}
            for spec in policy.strategy_weights:
                try:
                    sub_pnl = load_forward_daily_pnl(
                        paper_book_root,
                        spec.strategy_id,
                        capital_base=config.initial_capital,
                    )
                except Exception:
                    sub_pnl = pd.DataFrame()
                if (
                    sub_pnl.empty
                    or "trade_date" not in sub_pnl.columns
                    or "nav" not in sub_pnl.columns
                ):
                    continue
                sub_td = pd.to_datetime(sub_pnl["trade_date"], errors="coerce")
                sub_nav = pd.to_numeric(sub_pnl["nav"], errors="coerce")
                sub_mask = sub_td.notna() & sub_td.lt(as_of) & sub_nav.notna() & sub_nav.gt(0)
                sub_pit = (
                    pd.DataFrame({"trade_date": sub_td[sub_mask], "nav": sub_nav[sub_mask]})
                    .sort_values("trade_date")
                    .drop_duplicates(subset=["trade_date"], keep="last")
                )
                if len(sub_pit) >= 3:
                    s_nav = pd.Series(
                        sub_pit["nav"].to_numpy(dtype=float),
                        index=pd.DatetimeIndex(sub_pit["trade_date"]),
                    )
                    s_ret = s_nav.pct_change().dropna().tail(meta_lookback)
                    if not s_ret.empty:
                        ret_cols[(spec.strategy_id, spec.version)] = s_ret
            if ret_cols:
                strategy_returns_pit = pd.DataFrame(ret_cols).sort_index()

        aggregation = allocator.aggregate(
            strategy_targets,
            instrument_master=instruments,
            strategy_returns_pit=strategy_returns_pit,
            realized_ann_vol=realized_ann_vol,
            as_of_date=as_of,
        )
    effective_target_weights = dict(aggregation.target_weights)
    if aggregation.status == "REJECTED":
        fallback_date = state.last_rebalance_date or state.last_plan_date
        if fallback_date:
            prev_session = session_path(portfolio_book_root, portfolio_id, fallback_date)
            if (prev_session / "plan_manifest.json").exists():
                prev_df = read_forward_target(prev_session)
                prev_weights: dict[str, float] = {}
                for item in prev_df.itertuples():
                    code = str(item.security_code)
                    w = float(item.target_weight) * float(getattr(item, "exposure_multiplier", 1.0))
                    if w > 0:
                        prev_weights[code] = prev_weights.get(code, 0.0) + w
                effective_target_weights = prev_weights
    next_exec = _next_session(calendar, as_of)
    target_rows = [
        {
            "trade_date": as_of,
            "security_code": code,
            "target_weight": float(weight),
            "exposure_multiplier": 1.0,
            "strategy_id": portfolio_id,
            "strategy_version": "portfolio_v1",
            "intent_id": f"{portfolio_id}_{trade_date_str}",
        }
        for code, weight in sorted(effective_target_weights.items())
    ]
    target_frame = (
        pd.DataFrame(target_rows)
        if target_rows
        else pd.DataFrame(
            columns=[
                "trade_date",
                "security_code",
                "target_weight",
                "exposure_multiplier",
                "strategy_id",
                "strategy_version",
                "intent_id",
            ]
        )
    )
    if aggregation.status == "BLOCKED_SUBSTRATEGY":
        action = "HOLD_LAST_TARGET" if target_rows else "NO_POSITION"
    elif aggregation.status == "REJECTED":
        action = "HOLD_LAST_TARGET" if target_rows else "NO_POSITION"
    elif aggregation.status in {"READY", "CAPPED"}:
        if target_rows:
            action = "REBALANCE"
        elif state.holdings:
            action = "LIQUIDATE_TO_CASH"
        else:
            action = "NO_POSITION"
    else:
        action = "HOLD_LAST_TARGET" if state.last_target_snapshot else "NO_POSITION"
    plan_blocks = (
        list(failed_sub_strategies)
        if failed_sub_strategies
        else (["PORTFOLIO_RISK_REJECTED"] if aggregation.status == "REJECTED" else [])
    )
    effective_plan_status = (
        "REJECTED_RISK_LIMIT" if aggregation.status == "REJECTED" else aggregation.status
    )
    existing_plan = session_path(portfolio_book_root, portfolio_id, trade_date_str)
    if not (existing_plan / "plan_manifest.json").exists():
        known_at = _known_at(frames, as_of)
        effective_next = (
            next_exec if next_exec is not None else pd.Timestamp(as_of) + pd.tseries.offsets.BDay(1)
        )
        decision_at = _decision_timestamp(
            as_of,
            effective_next,
            known_at=known_at,
            timing_version=config.decision_timing_version,
        )
        planned_orders = _build_simulated_target_orders(
            target_frame,
            prices=prices,
            as_of=as_of,
            state=state,
            scenario=config.scenario,
        )
        exec_date_str = effective_next.date().isoformat()
        exec_window = _execution_window_start(effective_next).isoformat()
        write_forward_plan_v4(
            portfolio_book_root,
            trade_date=trade_date_str,
            expected_execution_date=exec_date_str,
            strategy_id=portfolio_id,
            strategy_version="portfolio_v1",
            action=action,
            plan_status=effective_plan_status,
            intent=target_frame,
            carried_target=target_frame,
            planned_orders=planned_orders,
            config_sha256=sha256_file(policy_path),
            data_bundle_sha256=bundle_hash,
            data_policy_id="portfolio_policy/1.0",
            evidence_set_id=config.evidence_set_id or registry_hash[:12],
            freeze_id=portfolio_id,
            release_sha256=config.release_sha256,
            known_at=known_at.isoformat(),
            decision_at=decision_at.isoformat(),
            decision_timing_version=config.decision_timing_version,
            execution_window_start=exec_window,
            previous_settlement_sha256=state.last_settlement_sha256,
            evidence_class=config.evidence_mode,
            blocks=plan_blocks,
        )

    breaches_payload = [
        {
            "rule_id": b.rule_id,
            "scope": b.scope,
            "observed_weight": round(b.observed_weight, 6),
            "limit_weight": round(b.limit_weight, 6),
            "action": b.action,
        }
        for b in aggregation.breaches
    ]
    effective_cash_weight = (
        max(0.0, 1.0 - sum(effective_target_weights.values()))
        if aggregation.status == "REJECTED"
        else aggregation.cash_weight
    )
    portfolio_target_path = existing_plan / "portfolio_target.json"
    if not portfolio_target_path.exists():
        write_json(
            portfolio_target_path,
            {
                "portfolio_id": portfolio_id,
                "trade_date": trade_date_str,
                "status": effective_plan_status,
                "policy_sha256": policy_sha,
                "raw_weights": dict(aggregation.raw_weights),
                "target_weights": dict(effective_target_weights),
                "cash_weight": effective_cash_weight,
                "attribution_by_code": {
                    code: dict(contrib) for code, contrib in aggregation.attribution_by_code.items()
                },
                "post_cap_attribution_by_code": {
                    code: dict(contrib)
                    for code, contrib in aggregation.post_cap_attribution_by_code.items()
                },
                "breaches": breaches_payload,
                "blocks": plan_blocks,
            },
        )
    risk_breaches_path = existing_plan / "risk_breaches.json"
    if not risk_breaches_path.exists():
        write_json(
            risk_breaches_path,
            {
                "schema_version": "portfolio_risk_breaches/1.0",
                "portfolio_id": portfolio_id,
                "trade_date": trade_date_str,
                "breach_policy": policy.breach_policy,
                "status": effective_plan_status,
                "breaches": breaches_payload,
            },
        )
    return {
        "portfolio_id": portfolio_id,
        "status": effective_plan_status,
        "action": action,
        "nav": settlement.get("nav", state.nav),
        "daily_pnl": settlement.get("daily_pnl"),
        "cash": settlement.get("cash", state.cash),
        "fees": settlement.get("fees", 0.0),
        "slippage": settlement.get("slippage", 0.0),
        "filled_notional": settlement.get("filled_notional", 0.0),
        "fill_ratio": settlement.get("fill_ratio"),
        "target_drift": settlement.get("target_drift"),
        "settlement_date": settlement.get("settlement_date"),
        "settlement_artifact_path": settlement.get("settlement_artifact_path"),
        "target_weights": dict(effective_target_weights),
        "cash_weight": effective_cash_weight,
        "breaches": breaches_payload,
        "blocks": plan_blocks,
        "attribution_by_code": {
            code: dict(contrib) for code, contrib in aggregation.attribution_by_code.items()
        },
        "post_cap_attribution_by_code": {
            code: dict(contrib)
            for code, contrib in aggregation.post_cap_attribution_by_code.items()
        },
        "artifact_path": str(existing_plan),
    }
