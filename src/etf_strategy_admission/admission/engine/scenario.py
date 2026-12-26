"""Scenario execution engine for ETF target-weight strategies."""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ...accounting import TargetWeightAccount, assert_accounting_invariants
from ...accounting.target_weight import deduplicate_day_corporate_actions
from ...config import AdmissionConfig, StrategyAllocation
from ...core.io import atomic_write_parquet
from ...core.parsing import normalize_trade_date
from ...core.rebalance_calendar import should_rebalance_on_date
from ...data.contracts import ETFDataProvider
from ...data.corporate_actions import (
    synthesize_missing_corporate_actions_from_adj_factor,
)
from ...data.views import StrategyDataView
from ...execution import execute_rebalance
from ...intent.models import IntentValidationResult, empty_intent_frame
from ...intent.validation import validate_intents
from ...models import DecisionContext, ExecutionScenario
from ...registry_capabilities import resolve_default_price_mode
from ...rules import is_v2_or_newer_rules
from ...runtime_spec import RuntimeSpec
from ...strategy_api import StrategyRequest

_synthesize_missing_corporate_actions_from_adj_factor = (
    synthesize_missing_corporate_actions_from_adj_factor
)


def _resolve_strategy_data_view() -> type[StrategyDataView]:
    """Honor monkeypatches applied to ``etf_strategy_admission.runner.StrategyDataView``."""
    facade = sys.modules.get("etf_strategy_admission.runner")
    if facade is not None:
        candidate = getattr(facade, "StrategyDataView", None)
        if isinstance(candidate, type):
            return candidate
    return StrategyDataView

HISTORICAL_T_CLOSE_TIMING_VERSION = "historical_t_close_1600/v1"


BUNDLE_KNOWN_AT_TIMING_VERSION = "bundle_known_at/v1"


class _ScenarioResult:
    def __init__(
        self,
        *,
        intents: pd.DataFrame,
        execution: pd.DataFrame,
        daily: pd.DataFrame,
        holdings: pd.DataFrame,
        cash: pd.DataFrame,
        rebalance: pd.DataFrame,
        rejected: pd.DataFrame,
        risk_board: pd.DataFrame | None = None,
        snapshots: pd.DataFrame | None = None,
        blocked_reason_codes: tuple[str, ...] = (),
    ) -> None:
        self.intents = intents
        self.execution = execution
        self.daily = daily
        self.holdings = holdings
        self.cash = cash
        self.rebalance = rebalance
        self.rejected = rejected
        self.risk_board = risk_board if risk_board is not None else pd.DataFrame()
        self.snapshots = snapshots if snapshots is not None else pd.DataFrame()
        self.blocked_reason_codes = blocked_reason_codes


def _parse_known_at_utc(series: pd.Series) -> pd.Series:
    """
    Parse possibly mixed naive/tz-aware known_at values, localizing naive to Asia/Shanghai before
    UTC.
    """
    if series.empty:
        return pd.Series(dtype="datetime64[ns, UTC]", index=series.index)
    if pd.api.types.is_datetime64_any_dtype(series):
        if series.dt.tz is None:
            return series.dt.tz_localize("Asia/Shanghai").dt.tz_convert("UTC")
        return series.dt.tz_convert("UTC")
    parsed = pd.to_datetime(series, errors="coerce")
    if not parsed.isna().any() and pd.api.types.is_datetime64_any_dtype(parsed):
        if parsed.dt.tz is None:
            return parsed.dt.tz_localize("Asia/Shanghai").dt.tz_convert("UTC")
        return parsed.dt.tz_convert("UTC")

    def _one(val: object) -> pd.Timestamp:
        if val is None or pd.isna(val):
            return pd.NaT
        ts = pd.Timestamp(val)
        if pd.isna(ts):
            return pd.NaT
        if ts.tzinfo is None:
            return ts.tz_localize("Asia/Shanghai").tz_convert("UTC")
        return ts.tz_convert("UTC")

    return pd.Series([_one(v) for v in series], index=series.index, dtype="datetime64[ns, UTC]")


@dataclass(frozen=True)
class _PreparedFrame:
    kind: str
    frame: pd.DataFrame
    trade_dates_ns: Any = None
    known_at_ns: Any = None
    ex_dates: pd.Series | None = None
    known_at_utc: pd.Series | None = None


def _run_strategy_scenario(
    *,
    allocation: StrategyAllocation,
    runtime: RuntimeSpec,
    strategy: object,
    strategy_family: str = "",
    contract_profile_id: str = "",
    provider: ETFDataProvider,
    instruments: pd.DataFrame,
    prices: pd.DataFrame,
    data_frames: dict[str, pd.DataFrame],
    allowed_fields: dict[str, tuple[str, ...]] | None,
    calendar: pd.DatetimeIndex,
    snapshot_id: str,
    config: AdmissionConfig,
    scenario: ExecutionScenario,
    benchmark: dict[str, object],
    rejection_path: Path | None = None,
) -> _ScenarioResult:
    prices = prices.copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    prices = prices.sort_values("trade_date", kind="mergesort").reset_index(drop=True)
    prices_dates_ns = prices["trade_date"].to_numpy(dtype="datetime64[ns]")
    prices_known_ns = (
        _parse_known_at_utc(prices["known_at"])
        .dt.tz_convert("UTC")
        .dt.tz_localize(None)
        .to_numpy(dtype="datetime64[ns]")
        if "known_at" in prices.columns and not prices.empty
        else None
    )
    bars_by_date: dict[pd.Timestamp, pd.DataFrame] = {
        pd.Timestamp(dt): grp for dt, grp in prices.groupby("trade_date", sort=False)
    }
    close_by_date: dict[pd.Timestamp, dict[str, float]] = {
        dt: dict(zip(grp["security_code"], grp["close"], strict=False))
        for dt, grp in bars_by_date.items()
    }
    prepared_frames: dict[str, _PreparedFrame] = {}
    for _name, _frame in data_frames.items():
        _cur = _frame.copy()
        if "trade_date" in _cur.columns:
            _cur["trade_date"] = pd.to_datetime(_cur["trade_date"])
            _cur = _cur.sort_values("trade_date", kind="mergesort").reset_index(drop=True)
            _known_ns = (
                _parse_known_at_utc(_cur["known_at"])
                .dt.tz_convert("UTC")
                .dt.tz_localize(None)
                .to_numpy(dtype="datetime64[ns]")
                if "known_at" in _cur.columns and not _cur.empty
                else None
            )
            prepared_frames[_name] = _PreparedFrame(
                kind="trade_date",
                frame=_cur,
                trade_dates_ns=_cur["trade_date"].to_numpy(dtype="datetime64[ns]"),
                known_at_ns=_known_ns,
            )
        elif "ex_date" in _cur.columns:
            _ex_dt = pd.to_datetime(_cur["ex_date"], errors="coerce")
            _known_utc = (
                _parse_known_at_utc(_cur["known_at"])
                if "known_at" in _cur.columns and not _cur.empty
                else None
            )
            prepared_frames[_name] = _PreparedFrame(
                kind="ex_date",
                frame=_cur,
                ex_dates=_ex_dt,
                known_at_utc=_known_utc,
            )
        else:
            prepared_frames[_name] = _PreparedFrame(kind="static", frame=_cur)
    resolved_price_basis = str(getattr(provider, "price_basis", "qfq_legacy") or "qfq_legacy")
    ca_frame_orig = (
        _synthesize_missing_corporate_actions_from_adj_factor(
            data_frames.get("etf_market_daily"),
            data_frames.get("corporate_actions"),
            price_basis=resolved_price_basis,
        )
        if resolved_price_basis == "raw_with_adj_factor"
        else data_frames.get("corporate_actions")
    )
    if ca_frame_orig is not None:
        data_frames = dict(data_frames)
        data_frames["corporate_actions"] = ca_frame_orig
    ca_by_ex_date: dict[pd.Timestamp, pd.DataFrame] = {}
    if ca_frame_orig is not None and not ca_frame_orig.empty and "ex_date" in ca_frame_orig.columns:
        _ca_ex_norm = normalize_trade_date(ca_frame_orig["ex_date"])
        for _ex_dt_val, _ca_grp in ca_frame_orig.groupby(_ca_ex_norm, sort=False):
            if pd.notna(_ex_dt_val):
                ca_by_ex_date[pd.Timestamp(_ex_dt_val)] = deduplicate_day_corporate_actions(_ca_grp)
    account = TargetWeightAccount(capital_base=1_000_000.0)
    intent_frames: list[pd.DataFrame] = []
    rejected_frames: list[pd.DataFrame] = []
    execution_frames: list[pd.DataFrame] = []
    rebalance_rows: list[dict[str, object]] = []
    risk_boards: list[pd.DataFrame] = []
    snapshot_rows: list[dict[str, object]] = []
    blocked_reason_codes: list[str] = []
    previous_intents = empty_intent_frame()
    current_target: dict[str, float] = {}
    current_intent_id = f"{runtime.strategy_id}_{calendar[0].date().isoformat()}"
    last_scheduled_rebalance: pd.Timestamp | None = None
    explicit_price_mode = (
        str(runtime.signal_config.get("price_mode", "")).strip().lower()
        if isinstance(runtime.signal_config, dict)
        else ""
    )
    view_price_mode = (
        explicit_price_mode
        if explicit_price_mode in {"raw", "hfq"}
        else resolve_default_price_mode(
            runtime.strategy_id,
            family=strategy_family,
            contract_profile_id=contract_profile_id,
        )
    )
    known_cutoffs = _historical_known_cutoffs(
        data_frames,
        calendar,
        timing_version=config.decision_timing_version,
    )
    for index, as_of in enumerate(calendar[:-1]):
        effective = calendar[index + 1]
        context = _context(
            config=config,
            as_of=as_of,
            effective=effective,
            snapshot_id=snapshot_id,
            known_cutoff=known_cutoffs[normalize_trade_date(as_of)],
        )
        scheduled = _should_rebalance(
            runtime,
            pd.Timestamp(as_of),
            last_scheduled_rebalance,
            calendar=calendar,
        )
        if scheduled:
            as_of_ts = pd.Timestamp(context.as_of_date)
            as_of_ns = np.datetime64(as_of_ts.value, "ns")
            cutoff_ts = pd.Timestamp(context.known_cutoff)
            cutoff_utc = (
                cutoff_ts.tz_localize("Asia/Shanghai").tz_convert("UTC")
                if cutoff_ts.tzinfo is None
                else cutoff_ts.tz_convert("UTC")
            )
            cutoff_ns = np.datetime64(cutoff_utc.tz_localize(None).value, "ns")
            p_pos = int(np.searchsorted(prices_dates_ns, as_of_ns, side="right"))
            bounded_prices = prices.iloc[:p_pos]
            if prices_known_ns is not None and p_pos > 0:
                pk_arr = prices_known_ns[:p_pos]
                pk_mask = np.isnat(pk_arr) | (pk_arr <= cutoff_ns)
                if not bool(pk_mask.all()):
                    bounded_prices = bounded_prices.loc[pk_mask]
            bounded_frames: dict[str, pd.DataFrame] = {}
            for name, pf in prepared_frames.items():
                if pf.kind == "trade_date":
                    pos = int(np.searchsorted(pf.trade_dates_ns, as_of_ns, side="right"))
                    sliced = pf.frame.iloc[:pos]
                    if pf.known_at_ns is not None and pos > 0:
                        k_arr = pf.known_at_ns[:pos]
                        # Preserve NaT rows so StrategyDataView fails closed on bad known_at.
                        k_mask = np.isnat(k_arr) | (k_arr <= cutoff_ns)
                        if not bool(k_mask.all()):
                            sliced = sliced.loc[k_mask]
                    bounded_frames[name] = sliced
                elif pf.kind == "ex_date":
                    if pf.ex_dates is None:
                        raise ValueError(f"prepared ex_date frame missing ex_dates: {name}")
                    mask = pf.ex_dates.le(as_of_ts)
                    if pf.known_at_utc is not None and not pf.frame.empty:
                        mask = mask & pf.known_at_utc.le(cutoff_utc)
                    bounded_frames[name] = pf.frame.loc[mask]
                else:
                    bounded_frames[name] = pf.frame
            data_view = _resolve_strategy_data_view()(
                bounded_prices,
                instruments,
                as_of_ts,
                pd.Timestamp(context.known_cutoff),
                _dataset_frames=bounded_frames,
                _allowed_fields=allowed_fields,
                price_mode=view_price_mode,
            )
            last_scheduled_rebalance = pd.Timestamp(as_of)
            as_of_close_map = dict(close_by_date.get(as_of_ts, {}))
            p_state = account.state_view(context.as_of_date, as_of_close_map)
            result = _evaluate_strategy(
                strategy,
                StrategyRequest(
                    runtime=runtime,
                    context=context,
                    data=data_view,
                    trigger="schedule",
                    portfolio_state=p_state,
                ),
            )
            if result.status == "DATA_BLOCKED":
                blocked_reason_codes.extend(result.reason_codes or ("STRATEGY_DATA_BLOCKED",))
                validation = validate_intents(
                    pd.DataFrame(),
                    runtime=runtime,
                    context=context,
                    instruments=data_view.instrument_master(),
                    previous_intents=previous_intents,
                    hard_risk_blocks=False,
                )
                current_target = {}
            elif result.status == "NO_REBALANCE":
                validation = validate_intents(
                    pd.DataFrame(),
                    runtime=runtime,
                    context=context,
                    instruments=data_view.instrument_master(),
                    previous_intents=previous_intents,
                    hard_risk_blocks=is_v2_or_newer_rules(config.decision_rule_set),
                )
            else:
                validation = validate_intents(
                    result.intents,
                    runtime=runtime,
                    context=context,
                    instruments=data_view.instrument_master(),
                    previous_intents=previous_intents,
                    cash_target_weight=(
                        result.snapshot.cash_target_weight
                        if result.status == "READY" and result.snapshot is not None
                        else None
                    ),
                    hard_risk_blocks=is_v2_or_newer_rules(config.decision_rule_set),
                )
            if validation.risk_board is not None and not validation.risk_board.empty:
                risk_boards.append(validation.risk_board)
            if result.snapshot is not None:
                snapshot_rows.append(result.snapshot.payload())
        else:
            result = None
            validation = validate_intents(
                pd.DataFrame(),
                runtime=runtime,
                context=context,
                instruments=instruments,
                previous_intents=previous_intents,
                hard_risk_blocks=is_v2_or_newer_rules(config.decision_rule_set),
            )
        intent_rejected_today = not validation.rejected.empty
        if intent_rejected_today:
            rejected_frames.append(validation.rejected.copy())
            if rejection_path is not None:
                atomic_write_parquet(
                    rejection_path,
                    pd.concat(rejected_frames, ignore_index=True),
                    index=False,
                )
            if not is_v2_or_newer_rules(config.decision_rule_set):
                raise ValueError(
                    "intent validation rejected rows for "
                    f"{allocation.strategy_id}/{scenario.scenario_id}"
                )
            blocked_reason_codes.extend(
                validation.reason_codes
                or tuple(validation.rejected["rule_id"].astype(str).drop_duplicates())
            )
            validation = IntentValidationResult(
                valid=empty_intent_frame(),
                rejected=validation.rejected,
                warnings=validation.warnings,
                status="DATA_BLOCKED",
                reason_codes=validation.reason_codes,
                risk_board=validation.risk_board,
            )
            # Rules v2 rejection: HOLD existing target/positions; never clear to empty target.
        intent_frames.append(validation.valid)
        if not validation.valid.empty:
            non_empty_prev = [f for f in (previous_intents, validation.valid) if not f.empty]
            previous_intents = (
                pd.concat(non_empty_prev, ignore_index=True)
                if non_empty_prev
                else empty_intent_frame()
            )
        if (
            result is not None
            and result.status == "READY"
            and validation.valid.empty
            and not intent_rejected_today
        ):
            # An empty READY snapshot is an explicit clear-all instruction.
            current_target = {}
            current_intent_id = f"{runtime.strategy_id}_{context.as_of_date.isoformat()}"
        elif not validation.valid.empty:
            current_intent_id = str(validation.valid["intent_id"].iloc[0])
            current_target = {
                str(code): float(weight) * float(multiplier)
                for code, weight, multiplier in zip(
                    validation.valid["security_code"],
                    validation.valid["target_weight"],
                    validation.valid["exposure_multiplier"],
                    strict=True,
                )
            }
        intent_id = current_intent_id
        target = dict(current_target)
        as_of_key = pd.Timestamp(as_of)
        eff_key = pd.Timestamp(effective)
        current_close = dict(close_by_date.get(as_of_key, {}))
        _nb = bars_by_date.get(eff_key)
        next_bars = _nb.copy() if _nb is not None else prices.iloc[0:0].copy()
        account.on_session_start()
        if "corporate_actions" in data_frames:
            ca_frame = data_frames.get("corporate_actions")
            account.apply_corporate_actions(eff_key, ca_frame)
            day_ca = ca_by_ex_date.get(normalize_trade_date(eff_key))
            if day_ca is not None and not day_ca.empty:
                ca_priority = {"cash_dividend": 0, "split": 1, "reverse_split": 1}
                ca_rows = sorted(
                    day_ca.itertuples(),
                    key=lambda r: ca_priority.get(
                        str(getattr(r, "action_type", "")).strip().lower(), 2
                    ),
                )
                for ca_row in ca_rows:
                    ca_code = str(getattr(ca_row, "security_code", getattr(ca_row, "code", "")))
                    if ca_code not in current_close or pd.isna(current_close[ca_code]):
                        continue
                    base_px = float(current_close[ca_code])
                    if not (base_px > 0 and math.isfinite(base_px)):
                        continue
                    atype = str(getattr(ca_row, "action_type", "")).strip().lower()
                    if atype == "cash_dividend":
                        div_ps = float(getattr(ca_row, "cash_per_share", 0.0) or 0.0)
                        if math.isfinite(div_ps) and div_ps > 0:
                            current_close[ca_code] = max(1e-6, base_px - div_ps)
                    elif atype in {"split", "reverse_split"}:
                        ratio = float(getattr(ca_row, "split_ratio", 1.0) or 1.0)
                        if math.isfinite(ratio) and ratio > 0:
                            current_close[ca_code] = base_px / ratio
        account.apply_delistings(pd.Timestamp(effective), instruments, current_close)
        should_execute = (
            scheduled
            and result is not None
            and result.status == "READY"
            and not intent_rejected_today
        )
        if should_execute:
            if scenario.execution_model == "next_open":
                next_open_prices = {
                    str(r.security_code): float(r.open)
                    for r in next_bars.itertuples(index=False)
                    if pd.notna(getattr(r, "open", None))
                    and math.isfinite(float(getattr(r, "open")))
                    and float(getattr(r, "open")) > 0
                }
                exec_valuation_prices = {**current_close, **next_open_prices}
            else:
                exec_valuation_prices = current_close
            current_nav = float(account.cash or 0.0) + sum(
                shares * account.effective_price(code, exec_valuation_prices)
                for code, shares in account.holdings.items()
            )
            execution = execute_rebalance(
                run_id=config.run_id,
                strategy_id=runtime.strategy_id,
                strategy_version=runtime.strategy_version,
                intent_id=intent_id,
                trade_date=pd.Timestamp(effective),
                current_prices=exec_valuation_prices,
                execution_bars=next_bars,
                target_weights=target,
                current_holdings=account.holdings,
                cash=float(account.cash or 0.0),
                scenario=scenario,
                nav=current_nav,
                instrument_master=instruments,
                locked_shares=account.locked_shares,
            )
            account.apply_execution(
                execution.records,
                execution.cash_after,
                execution.holdings_after,
                instrument_master=instruments,
            )
            exec_records = execution.records
            total_fees = execution.total_fees
            total_filled_notional = execution.total_filled_notional
        else:
            exec_records = pd.DataFrame()
            total_fees = 0.0
            total_filled_notional = 0.0
        close_prices = (
            prices[prices["trade_date"].eq(effective)].set_index("security_code")["close"].to_dict()
        )
        account.close_day(
            pd.Timestamp(effective),
            close_prices,
            target,
            exec_records,
            total_fees,
        )
        execution_frames.append(exec_records)
        rebalance_rows.append(
            {
                "trade_date": pd.Timestamp(effective),
                "intent_id": intent_id,
                "target_weight_sum": float(sum(target.values())),
                "filled_notional": total_filled_notional,
                "total_fees": total_fees,
                "scenario_id": scenario.scenario_id,
            }
        )
    daily = account.daily_pnl()
    if not daily.empty:
        daily = daily.copy()
        daily["run_id"] = config.run_id
        daily["schema_version"] = "daily_portfolio_pnl/1.0"
        daily["strategy_id"] = runtime.strategy_id
        daily["strategy_version"] = runtime.strategy_version
        daily["scenario_id"] = scenario.scenario_id
        daily["period_label"] = "research"
        if "nav_open" not in daily.columns:
            denom = 1.0 + daily["net_return"]
            daily["nav_open"] = daily["nav"].where(denom.ne(0.0), 0.0) / denom.where(
                denom.ne(0.0), 1.0
            )
        benchmark_frame = benchmark["returns"]
        if isinstance(benchmark_frame, pd.DataFrame) and not benchmark_frame.empty:
            daily = daily.merge(benchmark_frame, on="trade_date", how="left", validate="one_to_one")
        else:
            daily["benchmark_return"] = float("nan")
        daily["benchmark_status"] = benchmark["status"]
        daily["full_benchmark_excess"] = daily["net_return"] - daily["benchmark_return"]
        daily["capital_allocated"] = account.capital_base
        daily["capital_matched_excess"] = daily["full_benchmark_excess"]
        daily["target_tracking_error"] = daily["actual_target_drift"]
    assert_accounting_invariants(
        daily,
        cash_ledger=account.cash_frame(),
        holdings=account.holdings_frame(),
    )
    execution_frame = (
        pd.concat([f for f in execution_frames if not f.empty], ignore_index=True)
        if any(not f.empty for f in execution_frames)
        else pd.DataFrame()
    )
    rejected_frame = (
        pd.concat(rejected_frames, ignore_index=True) if rejected_frames else pd.DataFrame()
    )
    return _ScenarioResult(
        intents=(
            pd.concat([f for f in intent_frames if not f.empty], ignore_index=True)
            if any(not f.empty for f in intent_frames)
            else pd.DataFrame()
        ),
        execution=execution_frame,
        daily=daily,
        holdings=account.holdings_frame(),
        cash=account.cash_frame(),
        rebalance=pd.DataFrame(rebalance_rows),
        rejected=rejected_frame,
        risk_board=pd.concat(risk_boards, ignore_index=True) if risk_boards else pd.DataFrame(),
        snapshots=pd.DataFrame(snapshot_rows),
        blocked_reason_codes=tuple(dict.fromkeys(blocked_reason_codes)),
    )


def _evaluate_strategy(strategy: object, request: StrategyRequest):
    """Invoke the new function contract (legacy adapters return DataFrames)."""
    if not callable(strategy):
        raise TypeError("registered strategy entrypoint is not callable")
    result = strategy(request)  # type: ignore[operator]
    if hasattr(result, "intents") and hasattr(result, "status"):
        return result
    from ...intent.models import IntentBuildResult

    if isinstance(result, pd.DataFrame):
        from ...intent.models import build_intent_snapshot

        snapshot = build_intent_snapshot(
            result,
            strategy_id=request.runtime.strategy_id,
            strategy_version=request.runtime.strategy_version,
            intent_id=str(result["intent_id"].iloc[0])
            if "intent_id" in result and not result.empty
            else f"{request.runtime.strategy_id}_{request.context.as_of_date.isoformat()}",
            as_of_date=request.context.as_of_date,
            universe_snapshot_id=request.context.data_snapshot_id,
            profile_id=request.runtime.profile_id,
            runtime_spec_hash=request.runtime.runtime_spec_hash,
        )
        return IntentBuildResult(intents=result, observations=result, snapshot=snapshot)
    raise TypeError("strategy entrypoint must return IntentBuildResult")


def _should_rebalance(
    runtime: RuntimeSpec,
    as_of: pd.Timestamp,
    previous: pd.Timestamp | None,
    *,
    calendar: pd.DatetimeIndex | None = None,
) -> bool:
    return should_rebalance_on_date(
        runtime.signal_config.get("rebalance", {}),
        as_of,
        previous,
        calendar=calendar,
    )


def _load_benchmark_returns(
    provider: ETFDataProvider, config: AdmissionConfig, calendar: pd.DatetimeIndex
) -> dict[str, object]:
    if config.benchmark_id == "cash":
        return {
            "status": "PASS",
            "returns": pd.DataFrame({"trade_date": calendar, "benchmark_return": 0.0}),
        }
    loader = getattr(provider, "benchmark_returns", None)
    if loader is None:
        return {"status": "BLOCK", "returns": pd.DataFrame()}
    frame = loader(config.benchmark_id, config.start, config.end)
    if not isinstance(frame, pd.DataFrame) or not {"trade_date", "benchmark_return"}.issubset(
        frame.columns
    ):
        return {"status": "BLOCK", "returns": pd.DataFrame()}
    frame = frame[["trade_date", "benchmark_return"]].copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    return {
        "status": "PASS"
        if frame["benchmark_return"].notna().all()
        and set(calendar).issubset(set(frame["trade_date"]))
        else "BLOCK",
        "returns": frame,
    }


def _context(
    *,
    config: AdmissionConfig,
    as_of: pd.Timestamp,
    effective: pd.Timestamp,
    snapshot_id: str,
    known_cutoff: pd.Timestamp,
) -> DecisionContext:
    effective_at = _shanghai_timestamp(effective).replace(
        hour=9, minute=30, second=0, microsecond=0
    )
    return DecisionContext(
        run_id=config.run_id,
        as_of_date=as_of.date(),
        known_cutoff=known_cutoff.to_pydatetime(),
        decision_at=known_cutoff.to_pydatetime(),
        effective_from=effective_at.to_pydatetime(),
        mode=config.mode,
        data_snapshot_id=snapshot_id,
    )



def _historical_known_cutoffs(
    data_frames: dict[str, pd.DataFrame],
    calendar: pd.DatetimeIndex,
    *,
    timing_version: str,
) -> dict[pd.Timestamp, pd.Timestamp]:
    sessions = normalize_trade_date(pd.DatetimeIndex(calendar))
    if timing_version == HISTORICAL_T_CLOSE_TIMING_VERSION:
        return {
            pd.Timestamp(session): _shanghai_timestamp(session).replace(
                hour=16, minute=0, second=0, microsecond=0
            )
            for session in sessions
        }
    if timing_version != BUNDLE_KNOWN_AT_TIMING_VERSION:
        raise ValueError(f"unsupported historical decision timing version: {timing_version}")
    cutoffs: dict[pd.Timestamp, pd.Timestamp] = {}
    for frame in data_frames.values():
        if not {"trade_date", "known_at"}.issubset(frame.columns):
            continue
        dates = pd.to_datetime(frame["trade_date"], errors="coerce")
        if dates.isna().any():
            raise ValueError("historical data contains invalid trade_date")
        if dates.dt.tz is not None:
            dates = dates.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
        known_at = pd.to_datetime(frame["known_at"], errors="coerce")
        if known_at.isna().any():
            raise ValueError("historical data contains invalid known_at")
        if known_at.dt.tz is None:
            known_at = known_at.dt.tz_localize("Asia/Shanghai")
        else:
            known_at = known_at.dt.tz_convert("Asia/Shanghai")
        known_by_session = (
            pd.DataFrame({"trade_date": dates.dt.normalize(), "known_at": known_at})
            .groupby("trade_date", sort=False)["known_at"]
            .max()
        )
        for session, cutoff in known_by_session.items():
            timestamp = pd.Timestamp(cutoff)
            existing = cutoffs.get(pd.Timestamp(session))
            if existing is None or timestamp > existing:
                cutoffs[pd.Timestamp(session)] = timestamp
    missing = [session.date().isoformat() for session in sessions[:-1] if session not in cutoffs]
    if missing:
        raise ValueError(
            "bundle_known_at/v1 requires explicit known_at for every decision session: "
            + ", ".join(missing[:5])
        )
    return cutoffs


def _shanghai_timestamp(value: object) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    return (
        timestamp.tz_localize("Asia/Shanghai")
        if timestamp.tzinfo is None
        else timestamp.tz_convert("Asia/Shanghai")
    )
