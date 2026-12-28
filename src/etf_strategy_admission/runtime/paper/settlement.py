"""L3 runtime paper settlement, order sizing, and gap-recovery helpers."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from ...accounting import TargetWeightAccount
from ...artifacts import sha256_json
from ...config import StrategyAllocation
from ...core.io import load_strict_json
from ...core.parsing import normalize_trade_date, require_trade_date
from ...data.corporate_actions import (
    synthesize_missing_corporate_actions_from_adj_factor,
)
from ...execution import execute_rebalance
from ...models import ExecutionScenario
from ...registry_capabilities import PRIMARY_DEFAULT_STRATEGY
from ..state.forward import (
    ForwardState,
    ForwardStateCorruptionError,
    load_forward_state,
    read_forward_target,
    session_path,
    settle_forward_plan_v4,
    write_forward_plan_v4,
)

_synthesize_missing_corporate_actions_from_adj_factor = (
    synthesize_missing_corporate_actions_from_adj_factor
)

if TYPE_CHECKING:
    from .scheduler import DailyPaperConfig


def _next_session(calendar: pd.DatetimeIndex, date: pd.Timestamp) -> pd.Timestamp | None:
    later = calendar[calendar > pd.Timestamp(date)]
    return pd.Timestamp(later[0]) if len(later) else None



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
    norm_as_of = normalize_trade_date(as_of)
    norm_td = normalize_trade_date(prices["trade_date"])
    bounded_prices = prices.loc[norm_td.le(norm_as_of)].copy()
    bounded_prices["trade_date"] = norm_td.loc[bounded_prices.index]
    close = bounded_prices.loc[bounded_prices["trade_date"].eq(norm_as_of)].set_index(
        "security_code"
    )["close"]
    last_valid_close = (
        bounded_prices.dropna(subset=["close"])
        .sort_values("trade_date", kind="mergesort")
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
        plan_date = require_trade_date(current.last_plan_date, "last_plan_date")
        plan_session = session_path(root, allocation.strategy_id, plan_date.date().isoformat())
        plan_path = plan_session / "plan_manifest.json"
        if not plan_path.exists():
            raise ForwardStateCorruptionError(
                f"state references missing forward plan: {plan_session}"
            )
        try:
            plan = load_strict_json(plan_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise ForwardStateCorruptionError(
                f"corrupt forward plan manifest: {plan_path}: {exc}"
            ) from exc
        expected = require_trade_date(plan["expected_execution_date"], "expected_execution_date")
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
    plan = load_strict_json(plan_session / "plan_manifest.json")
    planned_date = require_trade_date(plan["plan_date"], "plan_date")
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
            np.isfinite(valid_hist["_close_num"]) & valid_hist["_close_num"].gt(0)
        ]
        if not valid_hist.empty:
            for sec_code, px in (
                valid_hist.sort_values("trade_date", kind="mergesort")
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
    if (
        corporate_actions is not None
        and not corporate_actions.empty
        and "ex_date" in corporate_actions.columns
        and not execution_bars.empty
        and "security_code" in execution_bars.columns
    ):
        norm_settlement = normalize_trade_date(settlement_date)
        ca_ex_norm = normalize_trade_date(corporate_actions["ex_date"])
        day_ca = corporate_actions.loc[ca_ex_norm.eq(norm_settlement)]
        if not day_ca.empty:
            code_col = "security_code" if "security_code" in day_ca.columns else "code"
            if code_col in day_ca.columns:
                if "ex_reference_price" not in execution_bars.columns:
                    execution_bars["ex_reference_price"] = float("nan")
                for ca_code in day_ca[code_col].astype(str).unique():
                    adj_px = account.last_prices.get(ca_code)
                    if adj_px is not None and math.isfinite(float(adj_px)) and float(adj_px) > 0:
                        mask_c = (
                            execution_bars["security_code"].astype(str).eq(ca_code)
                            & execution_bars["ex_reference_price"].isna()
                        )
                        if mask_c.any():
                            execution_bars.loc[mask_c, "ex_reference_price"] = float(adj_px)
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


def _materialize_initial_forward_recovery(
    config: DailyPaperConfig,
    book_root: Path,
    plan_date: pd.Timestamp,
    execution_date: pd.Timestamp | None,
    *,
    strategy_id: str = PRIMARY_DEFAULT_STRATEGY[0],
    strategy_version: str = PRIMARY_DEFAULT_STRATEGY[1],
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
