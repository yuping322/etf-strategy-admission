"""L3 runtime portfolio aggregation layer for daily forward paper."""

from __future__ import annotations

import logging
import math
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from ...artifacts import sha256_file, sha256_json, write_json
from ...config import StrategyAllocation
from ...core.io import load_strict_json
from ...core.metrics import ASHARE_TRADING_DAYS_PER_YEAR
from ...core.parsing import coerce_finite_int, normalize_trade_date
from ...data.corporate_actions import resolve_effective_corporate_actions
from ...data.trading_calendar import next_session
from ...portfolio.aggregator import PortfolioAllocator, load_portfolio_policy
from ..state.forward import (
    ForwardStateCorruptionError,
    load_forward_daily_pnl,
    load_forward_state,
    read_forward_target,
    session_path,
    write_forward_plan_v4,
)
from .settlement import (
    _build_simulated_target_orders,
    _next_session,
    _settle_pending_and_recover_gaps,
)

if TYPE_CHECKING:
    from .scheduler import DailyPaperConfig

logger = logging.getLogger(__name__)


def _decision_timestamp(*args: Any, **kwargs: Any) -> Any:
    from .scheduler import _decision_timestamp as _fn

    return _fn(*args, **kwargs)


def _execution_window_start(*args: Any, **kwargs: Any) -> Any:
    from .scheduler import _execution_window_start as _fn

    return _fn(*args, **kwargs)


def _known_at(*args: Any, **kwargs: Any) -> Any:
    from .scheduler import _known_at as _fn

    return _fn(*args, **kwargs)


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
    input_fingerprint: str | None = None,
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
    next_exec = _next_session(calendar, as_of)
    if next_exec is None:
        next_exec = next_session(as_of)
    if pbc_path.exists():
        existing = load_strict_json(pbc_path)
        if (
            existing.get("portfolio_id") != portfolio_id
            or existing.get("portfolio_policy_sha256") != policy_sha
        ):
            raise ValueError("portfolio policy changed, use a new book")
    else:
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
    existing_plan = session_path(portfolio_book_root, portfolio_id, trade_date_str)
    plan_path = existing_plan / "plan_manifest.json"
    plan_fingerprint = input_fingerprint or sha256_json(
        {
            "policy": policy_sha,
            "registry": registry_hash,
            "price_basis": price_basis,
            "scenario": asdict(config.scenario),
            "initial_capital": config.initial_capital,
        }
    )
    if plan_path.exists():
        previous = load_strict_json(plan_path)
        if (
            previous.get("config_sha256") != plan_fingerprint
            or previous.get("data_bundle_sha256") != bundle_hash
            or previous.get("release_sha256") != config.release_sha256
            or previous.get("decision_timing_version") != config.decision_timing_version
        ):
            return {
                "status": "BLOCKED_ACCOUNTING",
                "portfolio_id": portfolio_id,
                "blocks": ["portfolio plan input conflict"],
                "artifact_path": str(existing_plan),
            }
    prices = frames["etf_market_daily"].copy()
    prices["trade_date"] = normalize_trade_date(prices["trade_date"])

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
        effective_pf_ca = resolve_effective_corporate_actions(
            prices,
            frames.get("corporate_actions"),
            price_basis=price_basis,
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
    for row in strategy_results:
        sid = str(row.get("strategy_id", ""))
        ver = str(row.get("version", ""))
        if (sid, ver) not in policy_pairs:
            continue
        status_str = str(row.get("status", "")).upper()
        artifact_raw = row.get("artifact_path")
        if status_str not in {"PASS", "READY"} or not artifact_raw:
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
        from ...portfolio.aggregator import PortfolioAggregationResult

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
        from ...portfolio.aggregator import _coerce_bool

        overlay_cfg = policy.vol_target_overlay or {}
        crash_cap_cfg = policy.offensive_sleeve_crash_vol_cap or {}
        use_vol_overlay = _coerce_bool(overlay_cfg.get("enabled", False))
        use_crash_vol_cap = _coerce_bool(crash_cap_cfg.get("enabled", False))
        use_meta_weights = policy.allocation_mode in {"hrp", "inv_vol"}

        realized_ann_vol: float | None = None
        if use_vol_overlay:
            raw_vlb = overlay_cfg.get("vol_lookback", overlay_cfg.get("lookback", 20))
            vol_lookback = coerce_finite_int(raw_vlb, 20, minimum=2)
            try:
                port_pnl = load_forward_daily_pnl(
                    portfolio_book_root,
                    portfolio_id,
                    capital_base=config.initial_capital,
                )
            except ForwardStateCorruptionError:
                raise
            except Exception as exc:
                logger.warning("Failed to load portfolio daily PnL for %s: %s", portfolio_id, exc)
                port_pnl = pd.DataFrame()
            if (
                not port_pnl.empty
                and "trade_date" in port_pnl.columns
                and "nav" in port_pnl.columns
            ):
                td_series = normalize_trade_date(port_pnl["trade_date"])
                nav_series = pd.to_numeric(port_pnl["nav"], errors="coerce")
                pit_mask = (
                    td_series.notna()
                    & td_series.lt(as_of)
                    & np.isfinite(nav_series)
                    & nav_series.gt(0)
                )
                pit_df = (
                    pd.DataFrame({"trade_date": td_series[pit_mask], "nav": nav_series[pit_mask]})
                    .sort_values("trade_date", kind="mergesort")
                    .drop_duplicates(subset=["trade_date"], keep="last")
                )
                if len(pit_df) >= 3:
                    rets = pit_df["nav"].pct_change(fill_method=None).dropna().tail(vol_lookback)
                    if len(rets) >= 2:
                        ann_scale = math.sqrt(float(ASHARE_TRADING_DAYS_PER_YEAR))
                        vol_val = float(rets.std(ddof=1) * ann_scale)
                        if math.isfinite(vol_val) and vol_val > 0.0:
                            realized_ann_vol = vol_val

        strategy_returns_pit: pd.DataFrame | None = None
        if use_meta_weights or use_crash_vol_cap:

            meta_cfg = policy.meta_weighting or {}
            meta_lookback = coerce_finite_int(meta_cfg.get("lookback", 60), 60, minimum=5)
            crash_lb = max(
                coerce_finite_int(crash_cap_cfg.get("vol_lookback", 30), 30, minimum=2),
                coerce_finite_int(crash_cap_cfg.get("ma_lookback", 30), 30, minimum=2),
                coerce_finite_int(crash_cap_cfg.get("short_return_lookback", 10), 10, minimum=2)
                + 2,
            )
            meta_lookback = max(meta_lookback, crash_lb)
            paper_book_root = state_root / "paper"
            ret_cols: dict[tuple[str, str], pd.Series] = {}
            for spec in policy.strategy_weights:
                try:
                    sub_pnl = load_forward_daily_pnl(
                        paper_book_root,
                        spec.strategy_id,
                        capital_base=config.initial_capital,
                    )
                except ForwardStateCorruptionError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Failed to load strategy daily PnL for %s: %s", spec.strategy_id, exc
                    )
                    sub_pnl = pd.DataFrame()
                if (
                    sub_pnl.empty
                    or "trade_date" not in sub_pnl.columns
                    or "nav" not in sub_pnl.columns
                ):
                    continue
                sub_td = normalize_trade_date(sub_pnl["trade_date"])
                sub_nav = pd.to_numeric(sub_pnl["nav"], errors="coerce")
                sub_mask = sub_td.notna() & sub_td.lt(as_of) & np.isfinite(sub_nav) & sub_nav.gt(0)
                sub_pit = (
                    pd.DataFrame({"trade_date": sub_td[sub_mask], "nav": sub_nav[sub_mask]})
                    .sort_values("trade_date", kind="mergesort")
                    .drop_duplicates(subset=["trade_date"], keep="last")
                )
                if len(sub_pit) >= 3:
                    s_nav = pd.Series(
                        sub_pit["nav"].to_numpy(dtype=float),
                        index=pd.DatetimeIndex(sub_pit["trade_date"]),
                    )
                    s_ret = s_nav.pct_change(fill_method=None).dropna().tail(meta_lookback)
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
    if not plan_path.exists():
        known_at = _known_at(frames, as_of)
        effective_next = next_exec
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
            config_sha256=plan_fingerprint,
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
        "plan_manifest_sha256": sha256_file(plan_path),
    }
