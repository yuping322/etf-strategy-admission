"""L3 runtime daily paper scheduler and isolated strategy runner."""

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
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from ...artifacts import sha256_file, sha256_json, write_json
from ...config import StrategyAllocation
from ...core.io import load_strict_json
from ...core.parsing import normalize_trade_date
from ...data.bundle import verify_bundle_manifest
from ...data.catalog import DataCatalog, DatasetSpec
from ...data.contracts import ETFDataProvider, validate_instrument_master, validate_price_panel
from ...data.corporate_actions import resolve_effective_corporate_actions, resolve_price_basis
from ...data.trading_calendar import calendar_hash, calendar_id, sessions
from ...data.universe import build_membership, load_universe_definition, membership_hash
from ...data.views import StrategyDataView
from ...intent.validation import validate_intents
from ...models import DecisionContext, ExecutionScenario, PortfolioStateView, PositionSnapshot
from ...portfolio.aggregator import load_portfolio_policy
from ...profiles import load_profile
from ...registry import StrategyRegistry
from ...registry_capabilities import (
    DEFAULT_LEGACY_STRATEGIES,
    check_profile_weight_cap,
    required_extra_datasets,
    resolve_default_price_mode,
)
from ...runtime_spec import build_runtime_spec
from ...strategy_api import StrategyRequest
from ...strategy_dispatch import _evaluate_strategy, _shanghai_timestamp, _should_rebalance
from ..state.forward import (
    PLAN_ACTIONS,
    ForwardStateCorruptionError,
    forward_exclusion,
    load_forward_state,
    rebuild_forward_state,
    session_path,
    write_forward_plan_v4,
)
from .portfolio_layer import _run_portfolio_layer
from .settlement import (
    _build_simulated_target_orders,
    _load_last_target,
    _materialize_initial_forward_recovery,
    _next_session,
    _settle_pending_and_recover_gaps,
)

DEFAULT_STRATEGIES = DEFAULT_LEGACY_STRATEGIES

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

    def __post_init__(self) -> None:
        if not math.isfinite(self.initial_capital) or self.initial_capital <= 0.0:
            raise ValueError(
                f"initial_capital must be finite and positive: {self.initial_capital}"
            )
        if self.strategy_timeout_seconds <= 0:
            raise ValueError(
                f"strategy_timeout_seconds must be positive: {self.strategy_timeout_seconds}"
            )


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
        write_json(job_root / "manifest.json", payload)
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
        min_commission=float(scenario_raw.get("min_commission", 0.0)),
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
    technical_evidence_loader: Callable[[Path], tuple[dict[str, Any], dict[str, Path]]]
    | None = None,
    data_policy_verifier: Callable[[Path, Path], dict[str, Any]] | None = None,
    data_policy_receipt_persister: Callable[[dict[str, Any], Path], Any] | None = None,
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
    if config.technical_evidence_set is not None and (
        config.mode != "personal_paper" or config.evidence_mode != "automated"
    ):
        raise ValueError("technical evidence requires personal_paper and automated mode")
    if automated_mode:
        if config.technical_evidence_set is None:
            raise ValueError("personal forward requires --technical-evidence-set")
        if technical_evidence_loader is None:
            raise ValueError(
                "personal forward requires technical_evidence_loader hook "
                "(use daily_paper.run_daily_paper facade)"
            )
        evidence, evidence_paths = technical_evidence_loader(config.technical_evidence_set)
        release_raw = load_strict_json(evidence_paths["release_manifest"])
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
            eligibility = load_strict_json(resolved_elig)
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
        release_raw = load_strict_json(release_manifest_path)
        declared_release = str(release_raw.get("release_sha256", ""))
        if declared_release and declared_release != config.release_sha256:
            raise ValueError("release manifest hash does not match configured release_sha256")
        bundle_root = config.data_bundle_root
        if bundle_root is None or not bundle_root.exists():
            raise ValueError("personal forward requires an explicit immutable data bundle path")
        policy_raw = load_strict_json(policy_path)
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
            eligibility = load_strict_json(resolved_elig)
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
        release_raw = load_strict_json(release_manifest_path)
        declared_release = str(release_raw.get("release_sha256", ""))
        if declared_release and declared_release != config.release_sha256:
            raise ValueError("release manifest hash does not match configured release_sha256")
        bundle_root = config.data_bundle_root
        if bundle_root is None:
            raise ValueError("official forward requires an explicit immutable data bundle path")
        if data_policy_verifier is None or data_policy_receipt_persister is None:
            raise ValueError(
                "official forward requires data_policy_verifier and "
                "data_policy_receipt_persister hooks (use daily_paper.run_daily_paper facade)"
            )
        governance_receipt = data_policy_verifier(policy_path, bundle_root)
        if governance_receipt["status"] != "PASS":
            raise ValueError(f"data policy conformance blocked: {governance_receipt['issues']}")
        data_policy_receipt_persister(governance_receipt, policy_path.parent)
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
    prices["trade_date"] = normalize_trade_date(prices["trade_date"])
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
                and normalize_trade_date(as_of) != normalize_trade_date(first_forward[0])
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
    resolved_price_basis = resolve_price_basis(provider)
    resolved_portfolio_policy = portfolio_policy or config.portfolio_policy
    registry_hash = sha256_json(
        [
            {"strategy_id": x.strategy_id, "version": x.version, "card": str(x.card_path)}
            for x in registry.list()
        ]
    )
    input_fingerprint = _compute_job_input_fingerprint(
        config=config,
        registry=registry,
        job_date=job_date,
        bundle_hash=bundle_hash,
        registry_hash=registry_hash,
        calendar_sha256=calendar_sha256,
        price_basis=resolved_price_basis,
        portfolio_policy=resolved_portfolio_policy,
    )
    release_token = config.release_sha256[:12] or "workspace"
    job_id = (
        job_id
        or f"daily_paper_{job_date}_{bundle_hash[:12]}_{release_token}_{input_fingerprint[:12]}"
    )
    job_root = state_root / "jobs" / f"job_id={job_id}"
    if (job_root / "manifest.json").exists():
        existing_manifest = load_strict_json(job_root / "manifest.json")
        _verify_job_manifest_input_consistency(
            existing_manifest,
            job_id=job_id,
            job_date=job_date,
            bundle_hash=bundle_hash,
            release_sha256=config.release_sha256,
            input_fingerprint=input_fingerprint,
            config=config,
        )
        _verify_job_plans(
            existing_manifest,
            config,
            state_root,
            registry,
            registry_hash,
            calendar_sha256,
            resolved_price_basis,
            resolved_portfolio_policy,
        )
        return existing_manifest
    results: list[dict[str, Any]] = []
    for allocation in config.strategies:
        result = _run_one_isolated(
            config=config,
            allocation=allocation,
            provider=provider,
            price_basis=resolved_price_basis,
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
            price_basis=resolved_price_basis,
            input_fingerprint=input_fingerprint,
        )
        pf_status = str(portfolio_summary.get("status", "")).upper()
        if pf_status not in {"PASS", "READY", "CAPPED"}:
            if pf_status in {
                "FAILED",
                "REJECTED_RISK_LIMIT",
                "BLOCKED_ACCOUNTING",
                "BLOCKED_DATA",
            }:
                overall = "FAILED"
            elif overall == "PASS":
                overall = "PARTIAL"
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
        "price_basis": resolved_price_basis,
        "input_fingerprint": input_fingerprint,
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
    explicit_basis = kwargs.get("price_basis")
    resolved_basis = resolve_price_basis(
        kwargs.get("provider"),
        explicit_price_basis=str(explicit_basis) if explicit_basis is not None else None,
    )
    child_kwargs = {k: v for k, v in kwargs.items() if k != "provider"}
    child_kwargs["provider"] = None
    child_kwargs["price_basis"] = resolved_basis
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
                result = load_strict_json(result_file)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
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
    try:
        write_json(target, payload)
    except ValueError as exc:
        write_json(
            target,
            _failed_strategy_result(
                allocation,
                type(exc).__name__,
                f"non-finite worker payload rejected: {exc}",
            ),
        )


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
    price_basis: str | None = None,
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
    required.update(required_extra_datasets(allocation.strategy_id))
    t_minus_1_datasets = {
        spec.logical_name for spec in _catalog_specs() if spec.known_at_rule == "T_minus_1_close"
    }
    prior_sessions = calendar[calendar < as_of]
    t_minus_1_floor = (
        normalize_trade_date(prior_sessions[-1])
        if len(prior_sessions)
        else normalize_trade_date(as_of - pd.offsets.BDay(1))
    )
    for dataset in required:
        frame = frames.get(dataset)
        if frame is None or frame.empty:
            blocks.append(f"missing_dataset:{dataset}")
            continue
        if "trade_date" in frame:
            dates = normalize_trade_date(frame["trade_date"]).dropna()
            min_fresh_date = t_minus_1_floor if dataset in t_minus_1_datasets else as_of
            if dates.empty or dates.max() < min_fresh_date:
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
        or _to_utc_series(
            market_frame.loc[
                normalize_trade_date(market_frame["trade_date"]).eq(as_of), "known_at"
            ],
            default_tz="Asia/Shanghai",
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
    # Scope identity to this strategy so a filtered run can be reused by a full run.
    plan_fingerprint = _compute_job_input_fingerprint(
        config=replace(config, strategies=(allocation,)),
        registry=registry,
        job_date=current_date,
        bundle_hash=bundle_hash,
        registry_hash=registry_hash,
        calendar_sha256=calendar_hash(calendar),
        price_basis=resolve_price_basis(provider, explicit_price_basis=price_basis),
        portfolio_policy=None,
    )
    if existing_plan.exists():
        try:
            existing = load_strict_json(existing_plan)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise ForwardStateCorruptionError(
                f"corrupt forward plan manifest: {existing_plan}: {exc}"
            ) from exc
        receipt = existing_plan.with_name("settlement_manifest.json")
        settled = load_strict_json(receipt) if receipt.is_file() else None
        existing_blocks = list(existing.get("blocks") or [])
        existing_plan_status = str(existing.get("plan_status") or "")
        existing_action = str(existing.get("action") or "")
        plan_status_upper = existing_plan_status.upper()
        # BLOCKED_SIGNAL describes a plan, not the job. Match the first run's
        # status even for legacy signal blocks without a reason list.
        if plan_status_upper in {"BLOCKED_ACCOUNTING", "FAILED", "REJECTED_RISK_LIMIT"}:
            idem_status = plan_status_upper
        elif existing_blocks or plan_status_upper in {"BLOCKED_SIGNAL", "BLOCKED_DATA"}:
            idem_status = "BLOCKED_DATA"
        else:
            if (
                existing.get("config_sha256") != plan_fingerprint
                or existing.get("data_bundle_sha256") != bundle_hash
                or existing.get("strategy_id") != allocation.strategy_id
                or existing.get("strategy_version") != allocation.version
                or existing.get("plan_date") != current_date
                or existing.get("release_sha256") != config.release_sha256
                or existing.get("decision_timing_version") != config.decision_timing_version
            ):
                raise ForwardStateCorruptionError(
                    f"forward plan input conflict: {existing_plan}. Use a new book for replay."
                )
            idem_status = "PASS"
        idem_settlement: dict[str, Any] = {}
        strat_book = book_root / f"strategy_id={allocation.strategy_id}"
        settled_session: Path | None = None
        if strat_book.exists():
            for cand in sorted(
                strat_book.glob("trade_date=*/settlement_manifest.json"), reverse=True
            ):
                try:
                    sm = load_strict_json(cand)
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                if str(sm.get("settlement_date", "")) == current_date:
                    settled_session = cand.parent
                    break
        if settled_session is not None:
            pnl_path = settled_session / "daily_portfolio_pnl.parquet"
            cash_path = settled_session / "cash.parquet"
            exec_path = settled_session / "execution.parquet"
            if pnl_path.exists():
                pnl_df = pd.read_parquet(pnl_path)
                if not pnl_df.empty:
                    last_pnl = pnl_df.iloc[-1]
                    nav_v = (
                        float(last_pnl["nav"])
                        if "nav" in last_pnl and pd.notna(last_pnl["nav"])
                        else state.nav
                    )
                    nav_open_v = (
                        float(last_pnl["nav_open"])
                        if "nav_open" in last_pnl and pd.notna(last_pnl["nav_open"])
                        else nav_v
                    )
                    idem_settlement["settlement_date"] = current_date
                    idem_settlement["nav"] = nav_v
                    idem_settlement["daily_pnl"] = nav_v - nav_open_v
                    if "fill_ratio" in last_pnl and pd.notna(last_pnl["fill_ratio"]):
                        idem_settlement["fill_ratio"] = float(last_pnl["fill_ratio"])
                    if "actual_target_drift" in last_pnl and pd.notna(
                        last_pnl["actual_target_drift"]
                    ):
                        idem_settlement["target_drift"] = float(last_pnl["actual_target_drift"])
            if cash_path.exists():
                cash_df = pd.read_parquet(cash_path)
                if (
                    not cash_df.empty
                    and "cash" in cash_df.columns
                    and pd.notna(cash_df["cash"].iloc[-1])
                ):
                    idem_settlement["cash"] = float(cash_df["cash"].iloc[-1])
            if exec_path.exists():
                exec_df = pd.read_parquet(exec_path)
                if not exec_df.empty:
                    fee_cols = [
                        c
                        for c in ("commission", "exchange_fee", "tax", "premium_discount_cost")
                        if c in exec_df.columns
                    ]
                    if fee_cols:
                        idem_settlement["fees"] = float(exec_df[fee_cols].sum().sum())
                    if "slippage_cost" in exec_df.columns:
                        idem_settlement["slippage"] = float(exec_df["slippage_cost"].sum())
                    if "filled_notional" in exec_df.columns:
                        idem_settlement["filled_notional"] = float(exec_df["filled_notional"].sum())
            idem_settlement["settlement_artifact_path"] = str(settled_session)
        return {
            "strategy_id": allocation.strategy_id,
            "version": allocation.version,
            "status": idem_status,
            "phase": "IDEMPOTENT",
            "action": existing_action,
            "blocks": existing_blocks,
            "artifact_path": str(existing_plan.parent),
            "plan_manifest_sha256": sha256_file(existing_plan),
            "health": {
                "plan_status": existing_plan_status,
            },
            "valid_forward_session": bool(
                idem_status == "PASS" and not forward_exclusion(existing, settled)
            ),
            **idem_settlement,
        }

    prices = frames["etf_market_daily"].copy()
    prices["trade_date"] = normalize_trade_date(prices["trade_date"])
    settlement: dict[str, Any] = {}
    if state.last_plan_date:
        effective_ca = resolve_effective_corporate_actions(
            prices,
            frames.get("corporate_actions"),
            price_basis=price_basis,
            provider=provider,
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
            cur = frame.loc[normalize_trade_date(frame["trade_date"]).le(as_of)].copy()
            if "known_at" in cur.columns and not cur.empty:
                known_utc = _to_utc_series(cur["known_at"], default_tz="Asia/Shanghai")
                cur = cur.loc[known_utc.le(cutoff_utc)]
            bounded[name] = cur
        elif "ex_date" in frame.columns:
            cur = frame.loc[normalize_trade_date(frame["ex_date"]).le(as_of)].copy()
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
        else resolve_default_price_mode(
            allocation.strategy_id,
            family=card.family,
            strategy_meta=card.raw,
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
            .loc[normalize_trade_date(bounded["etf_market_daily"]["trade_date"]).eq(as_of)]
            .set_index("security_code")["close"]
            .to_dict()
        )
        last_valid_close = (
            bounded["etf_market_daily"]
            .dropna(subset=["close"])
            .sort_values("trade_date", kind="mergesort")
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
            if not validation.valid.empty:
                cap_block = check_profile_weight_cap(
                    allocation.strategy_id,
                    allocation.profile_id,
                    pd.to_numeric(validation.valid["target_weight"], errors="coerce")
                    .dropna()
                    .tolist(),
                    strategy_meta=card.raw,
                )
                if cap_block is not None:
                    blocks.append(cap_block)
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
        config_sha256=plan_fingerprint,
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
        "plan_manifest_sha256": sha256_file(session_dir / "plan_manifest.json"),
        "health": health,
        "incident_codes": list(blocks),
        # This plan's own T+1 settlement is still outstanding.
        "valid_forward_session": False,
        **settlement,
    }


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


def _known_at(frames: dict[str, pd.DataFrame], as_of: pd.Timestamp) -> pd.Timestamp:
    """Use an explicit provider timestamp when available, never midnight by default."""
    frame = frames.get("etf_market_daily")
    if frame is not None and "known_at" in frame.columns:
        raw_values = frame.loc[normalize_trade_date(frame["trade_date"]).eq(as_of), "known_at"]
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
        raw = load_strict_json(path)
        return str(raw.get("policy_id", raw.get("eligibility_id", "")))
    except (OSError, ValueError, json.JSONDecodeError):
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
        raw = load_strict_json(path)
        return str(raw.get("freeze_id", ""))
    except (OSError, ValueError, json.JSONDecodeError):
        return ""


def _should_rebalance_forward(
    runtime: Any,
    as_of: pd.Timestamp,
    previous: str | None,
    *,
    calendar: pd.DatetimeIndex | None = None,
) -> bool:
    previous_date = pd.Timestamp(previous) if previous else None
    return _should_rebalance(runtime, pd.Timestamp(as_of), previous_date, calendar=calendar)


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
        "mode": config.mode,
        "evidence_mode": config.evidence_mode,
        "session_schema_version": "paper_session/4.0",
        "state_schema_version": "paper_book_state/3.0",
        "initial_capital": config.initial_capital,
        "account_isolation": "one_account_per_strategy",
        "strategies": [
            {"strategy_id": row.strategy_id, "strategy_version": row.version} for row in strategies
        ],
    }
    if path.exists():
        existing = load_strict_json(path)
        legacy_required = (
            "schema_version",
            "book_id",
            "session_schema_version",
            "state_schema_version",
            "initial_capital",
            "account_isolation",
            "strategies",
        )
        for key in legacy_required:
            if existing.get(key) != payload[key]:
                raise ValueError(f"paper book config conflict ({key}): {path}")
        for iso_key in ("mode", "evidence_mode"):
            if iso_key in existing and existing[iso_key] != payload[iso_key]:
                raise ValueError(
                    f"paper book config conflict ({iso_key}): "
                    f"existing={existing[iso_key]!r} vs requested={payload[iso_key]!r} ({path})"
                )
        extra_keys = set(existing) - set(payload)
        if extra_keys:
            raise ValueError(
                f"paper book config conflict (unexpected keys {sorted(extra_keys)}): {path}"
            )
        return
    write_json(path, payload)


def _compute_job_input_fingerprint(
    *,
    config: DailyPaperConfig,
    registry: StrategyRegistry,
    job_date: str,
    bundle_hash: str,
    registry_hash: str,
    calendar_sha256: str,
    price_basis: str,
    portfolio_policy: Path | None,
) -> str:
    """Compute a complete, deterministic fingerprint of all job inputs affecting outputs."""
    def _opt_file_sha(path: Path | None) -> str:
        return sha256_file(path) if path is not None and path.exists() else ""

    strategy_entries: list[dict[str, Any]] = []
    for alloc in config.strategies:
        card_sha = ""
        profile_sha = ""
        try:
            reg = registry.resolve(alloc.strategy_id, alloc.version)
            if reg.card_path.exists():
                card_sha = sha256_file(reg.card_path)
            ppath = reg.profile_path(alloc.profile_id)
            if ppath is not None and ppath.exists():
                profile_sha = sha256_file(ppath)
        except KeyError:
            pass
        strategy_entries.append(
            {
                "strategy_id": alloc.strategy_id,
                "version": alloc.version,
                "profile_id": alloc.profile_id,
                "allocation": float(alloc.allocation),
                "enabled": alloc.enabled,
                "run_state": alloc.run_state,
                "forward_start_after": alloc.forward_start_after,
                "forward_eligibility_sha256": _opt_file_sha(alloc.forward_eligibility),
                "freeze_manifest_sha256": _opt_file_sha(alloc.freeze_manifest),
                "required": bool(alloc.required),
                "card_sha256": card_sha,
                "profile_sha256": profile_sha,
            }
        )
    universe_sha = (
        sha256_file(config.universe_memberships)
        if config.universe_memberships is not None and config.universe_memberships.exists()
        else ""
    )
    portfolio_policy_sha = (
        sha256_file(portfolio_policy)
        if portfolio_policy is not None and portfolio_policy.exists()
        else ""
    )
    payload = {
        "schema_version": "daily_paper_job_inputs/2.0",
        "trade_date": job_date,
        "timezone": config.timezone,
        "bundle_sha256": bundle_hash,
        "registry_sha256": registry_hash,
        "calendar_sha256": calendar_sha256,
        "price_basis": price_basis,
        "release_id": config.release_id,
        "release_sha256": config.release_sha256,
        "book_id": config.book_id,
        "mode": config.mode,
        "evidence_mode": config.evidence_mode,
        "evidence_set_id": config.evidence_set_id,
        "initial_capital": float(config.initial_capital),
        "decision_timing_version": config.decision_timing_version,
        "forward_start_after": config.forward_start_after,
        "hard_risk_blocks": bool(config.hard_risk_blocks),
        "data_policy_sha256": _opt_file_sha(config.data_policy),
        "forward_eligibility_sha256": _opt_file_sha(config.forward_eligibility),
        "release_manifest_sha256": _opt_file_sha(config.release_manifest),
        "technical_evidence_set_sha256": _opt_file_sha(config.technical_evidence_set),
        "scenario": asdict(config.scenario),
        "strategies": strategy_entries,
        "universe_memberships_sha256": universe_sha,
        "portfolio_policy_sha256": portfolio_policy_sha,
    }
    return sha256_json(payload)


def _verify_job_manifest_input_consistency(
    existing: dict[str, Any],
    *,
    job_id: str,
    job_date: str,
    bundle_hash: str,
    release_sha256: str,
    input_fingerprint: str,
    config: DailyPaperConfig,
) -> None:
    """Verify an existing job manifest matches the requested computation inputs."""
    existing_fp = existing.get("input_fingerprint")
    if isinstance(existing_fp, str) and existing_fp:
        if existing_fp != input_fingerprint:
            raise ValueError(
                f"job_id={job_id!r} already exists with different computation inputs "
                f"(existing={existing_fp[:12]}, requested={input_fingerprint[:12]})"
            )
    else:
        raise ValueError(f"job_id={job_id!r} has no verifiable input fingerprint")
    if existing.get("job_id") != job_id:
        raise ValueError(f"job_id={job_id!r} identity conflict")
    if str(existing.get("trade_date", "")) != job_date:
        raise ValueError(
            f"job_id={job_id!r} trade_date conflict: "
            f"existing={existing.get('trade_date')!r} vs requested={job_date!r}"
        )
    if str(existing.get("bundle_sha256", "")) != bundle_hash:
        raise ValueError(f"job_id={job_id!r} bundle_sha256 conflict")
    if str(existing.get("release_sha256", "")) != release_sha256:
        raise ValueError(f"job_id={job_id!r} release_sha256 conflict")
    existing_strats = [
        (str(item.get("strategy_id", "")), str(item.get("version", "")))
        for item in existing.get("strategies", [])
        if isinstance(item, dict)
    ]
    requested_strats = [(alloc.strategy_id, alloc.version) for alloc in config.strategies]
    if existing_strats != requested_strats:
        raise ValueError(
            f"job_id={job_id!r} strategy set conflict: "
            f"existing={existing_strats} vs requested={requested_strats}"
        )


def _verify_job_plans(
    job: dict[str, Any],
    config: DailyPaperConfig,
    state_root: Path,
    registry: StrategyRegistry,
    registry_hash: str,
    calendar_sha256: str,
    price_basis: str,
    policy: Path | None,
) -> None:
    """A cached input fingerprint cannot attest to the current ledger files."""
    day = job["trade_date"]

    def verify(row: dict[str, Any], book: str, sid: str, version: str, fingerprint: str) -> None:
        root = state_root / book
        session = session_path(root, sid, day)
        path = session / "plan_manifest.json"
        try:
            if session.resolve() != session or path.is_symlink():
                raise ValueError("unexpected session path")
            plan = load_strict_json(path)
            expected_status = row["status"] if book == "portfolio" else row["health"]["plan_status"]
            if (
                plan["strategy_id"] != sid
                or plan["strategy_version"] != version
                or plan["plan_date"] != day
                or plan["plan_status"] != expected_status
                or expected_status not in {
                    "READY", "CAPPED", "NOT_SCHEDULED", "NO_REBALANCE_HOLD",
                    "EMPTY_SIGNAL_HOLD", "HOLD_NOT_SCHEDULED",
                }
                or not plan.get("planned_orders_sha256")
                or row.get("blocks")
                or plan["action"] != row["action"]
                or plan["action"] not in PLAN_ACTIONS
                or plan["blocks"] != []
                or plan["config_sha256"] != fingerprint
                or plan["data_bundle_sha256"] != job["bundle_sha256"]
                or plan["release_sha256"] != config.release_sha256
                or plan["decision_timing_version"] != config.decision_timing_version
                or (
                    "plan_manifest_sha256" in row
                    and row["plan_manifest_sha256"] != sha256_file(path)
                )
            ):
                raise ValueError("plan and job disagree")
            # The replay reader can infer an empty target for missing data.
            # A successful retry must also prove every immutable file exists.
            for name in (
                "target_portfolio_intent",
                "carried_target_portfolio_intent",
                "planned_orders",
            ):
                file = session / f"{name}.parquet"
                if not file.is_file() or file.is_symlink():
                    raise ValueError(f"missing or redirected {file.name}")
            rebuild_forward_state(root, sid, config.initial_capital, persist_cache=False)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise ForwardStateCorruptionError(f"invalid cached plan {path}: {exc}") from exc

    for row, alloc in zip(job["strategies"], config.strategies, strict=True):
        if row["status"] != "PASS":
            if job["status"] == "PASS":
                raise ForwardStateCorruptionError("cached PASS contains a failed strategy")
            continue
        fingerprint = _compute_job_input_fingerprint(
            config=replace(config, strategies=(alloc,)),
            registry=registry,
            job_date=day,
            bundle_hash=job["bundle_sha256"],
            registry_hash=registry_hash,
            calendar_sha256=calendar_sha256,
            price_basis=price_basis,
            portfolio_policy=None,
        )
        verify(row, "paper", alloc.strategy_id, alloc.version, fingerprint)
    summary = job.get("portfolio")
    if policy is not None:
        pid = load_portfolio_policy(policy).portfolio_id
        if not isinstance(summary, dict) or summary.get("portfolio_id") != pid:
            raise ForwardStateCorruptionError("missing or inconsistent cached portfolio")
        if summary.get("status") in {"READY", "CAPPED", "PASS"}:
            verify(summary, "portfolio", pid, "portfolio_v1", job["input_fingerprint"])
        elif job["status"] == "PASS":
            raise ForwardStateCorruptionError("cached PASS contains a failed portfolio")
    elif summary is not None:
        raise ForwardStateCorruptionError("unexpected cached portfolio")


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
        return load_strict_json(manifest_path)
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
    from ..reporting.daily_report import render_daily_report

    render_daily_report(manifest_path, report_dir)
    return payload
