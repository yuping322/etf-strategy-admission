"""Append-only forward paper sessions and replayable account state.

``paper_session/4.0`` is intentionally separate from the historical
``paper_session/2.0`` and ``3.0`` formats.  A plan is immutable once written;
settlement is an append-only artifact next to it.  The mutable state file is
only a cache and can always be rebuilt from the session artifacts.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from ...accounting import assert_accounting_invariants
from ...accounting.target_weight import deduplicate_day_corporate_actions
from ...artifacts import sha256_json, write_json
from ...core.hashing import sha256_file as _file_sha256
from ...core.io import load_strict_json
from ...core.parsing import normalize_trade_date
from ...data.trading_calendar import next_session, sessions
from .legacy_replay import _atomic_frame, _hash_frame

SCHEMA_VERSION = "paper_session/4.0"
STATE_SCHEMA_VERSION = "paper_book_state/3.0"
PLAN_ACTIONS = frozenset({"REBALANCE", "HOLD_LAST_TARGET", "NO_POSITION", "LIQUIDATE_TO_CASH"})
_CORE_STATE_KEYS = (
    "last_plan_date",
    "last_settled_date",
    "last_rebalance_date",
    "last_target_snapshot",
    "cash",
    "holdings",
    "nav",
    "last_settlement_sha256",
    "replay_sha256",
    "peak_nav",
    "avg_costs",
    "holding_sessions",
    "peak_prices",
)


class ForwardStateCorruptionError(ValueError):
    """Raised when forward session ledger or state chain is corrupted or inconsistent."""


@dataclass(frozen=True)
class ForwardState:
    last_plan_date: str | None
    last_settled_date: str | None
    last_rebalance_date: str | None
    last_target_snapshot: str | None
    cash: float
    holdings: Mapping[str, float]
    nav: float
    last_settlement_sha256: str | None
    replay_sha256: str
    cache_status: str = "REPLAYED"
    peak_nav: float | None = None
    avg_costs: Mapping[str, float] = field(default_factory=dict)
    holding_sessions: Mapping[str, int] = field(default_factory=dict)
    peak_prices: Mapping[str, float] = field(default_factory=dict)


def session_path(root: Path, strategy_id: str, trade_date: str) -> Path:
    return root / f"strategy_id={strategy_id}" / f"trade_date={trade_date}"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return load_strict_json(path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ForwardStateCorruptionError(f"corrupt forward json artifact: {path}: {exc}") from exc


def _write_json_immutable(path: Path, payload: dict[str, Any]) -> None:
    if path.exists():
        existing = _read_json(path)
        if existing != payload:
            raise FileExistsError(f"immutable forward artifact conflict: {path}")
        return
    write_json(path, payload)


def _same_immutable_payload(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Compare event payloads while allowing the append timestamp to be retried."""
    ignored = {"created_at"}
    return {key: value for key, value in left.items() if key not in ignored} == {
        key: value for key, value in right.items() if key not in ignored
    }


def _empty_target() -> pd.DataFrame:
    return pd.DataFrame(columns=["security_code", "target_weight"])


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, float) and math.isnan(value):
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    return str(value)


def _normalize_corporate_actions(
    corporate_actions: pd.DataFrame | list[Mapping[str, Any]] | None,
    split_ratios: Mapping[str, float] | None,
    settlement_date: str,
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    normalized_actions: list[dict[str, Any]] = []
    ratios: dict[str, float] = {}
    if isinstance(corporate_actions, pd.DataFrame):
        if not corporate_actions.empty:
            frame = corporate_actions
            if "ex_date" in frame.columns:
                target_dt = normalize_trade_date(settlement_date)
                ex_dates = normalize_trade_date(frame["ex_date"])
                frame = frame.loc[ex_dates.eq(target_dt)]
            frame = deduplicate_day_corporate_actions(frame)
            for row in frame.itertuples(index=False):
                code = _safe_str(getattr(row, "security_code", getattr(row, "code", "")))
                atype = _safe_str(getattr(row, "action_type", "")).strip().lower()
                if not code or not atype:
                    continue
                entry: dict[str, Any] = {
                    "security_code": code,
                    "action_type": atype,
                    "ex_date": settlement_date,
                }
                if atype in {"split", "reverse_split"}:
                    raw_ratio = getattr(row, "split_ratio", 1.0)
                    ratio = (
                        float(raw_ratio) if raw_ratio is not None and pd.notna(raw_ratio) else 1.0
                    )
                    if math.isfinite(ratio) and ratio > 0:
                        entry["split_ratio"] = ratio
                        ratios[code] = ratios.get(code, 1.0) * ratio
                elif atype == "cash_dividend":
                    raw_div = getattr(row, "cash_per_share", 0.0)
                    div = float(raw_div) if raw_div is not None and pd.notna(raw_div) else 0.0
                    if math.isfinite(div) and div > 0:
                        entry["cash_per_share"] = div
                normalized_actions.append(entry)
    elif isinstance(corporate_actions, list):
        for item in corporate_actions:
            if not isinstance(item, Mapping):
                continue
            code = _safe_str(item.get("security_code", item.get("code", "")))
            atype = _safe_str(item.get("action_type", "")).strip().lower()
            if not code or not atype:
                continue
            entry = {
                "security_code": code,
                "action_type": atype,
                "ex_date": _safe_str(item.get("ex_date"), settlement_date),
            }
            if atype in {"split", "reverse_split"}:
                raw_ratio = item.get("split_ratio", 1.0)
                ratio = float(raw_ratio) if raw_ratio is not None else 1.0
                if math.isfinite(ratio) and ratio > 0:
                    entry["split_ratio"] = ratio
                    ratios[code] = ratios.get(code, 1.0) * ratio
            elif atype == "cash_dividend":
                raw_div = item.get("cash_per_share", 0.0)
                div = float(raw_div) if raw_div is not None else 0.0
                if math.isfinite(div) and div > 0:
                    entry["cash_per_share"] = div
            normalized_actions.append(entry)
    if split_ratios:
        for code, raw_ratio in sorted(split_ratios.items()):
            ratio = float(raw_ratio)
            if math.isfinite(ratio) and ratio > 0:
                ratios[str(code)] = ratio
    normalized_actions.sort(key=lambda item: (item["security_code"], item["action_type"]))
    return normalized_actions, dict(sorted(ratios.items()))


def write_forward_plan_v4(
    root: Path,
    *,
    trade_date: str,
    expected_execution_date: str,
    strategy_id: str,
    strategy_version: str,
    action: str,
    plan_status: str,
    intent: pd.DataFrame,
    carried_target: pd.DataFrame,
    planned_orders: pd.DataFrame,
    config_sha256: str,
    data_bundle_sha256: str,
    data_policy_id: str,
    evidence_set_id: str,
    freeze_id: str,
    release_sha256: str,
    known_at: str,
    decision_at: str,
    decision_timing_version: str,
    execution_window_start: str,
    previous_settlement_sha256: str | None,
    evidence_class: str = "engineering",
    blocks: list[str] | None = None,
) -> Path:
    if action not in PLAN_ACTIONS:
        raise ValueError(f"unsupported forward plan action: {action}")
    if action == "REBALANCE" and intent.empty:
        raise ValueError("REBALANCE requires a non-empty intent")
    if action == "HOLD_LAST_TARGET" and carried_target.empty:
        raise ValueError("HOLD_LAST_TARGET requires a carried target")
    session = session_path(root, strategy_id, trade_date)
    session.mkdir(parents=True, exist_ok=True)
    if action == "LIQUIDATE_TO_CASH":
        target = _empty_target()
    elif action == "REBALANCE":
        target = intent
    else:
        target = carried_target
    plan = {
        "schema_version": SCHEMA_VERSION,
        "session_id": f"{strategy_id}_{strategy_version}_{trade_date}",
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "plan_date": trade_date,
        "expected_execution_date": expected_execution_date,
        "action": action,
        "plan_status": plan_status,
        "intent_id": _safe_str(intent["intent_id"].iloc[0])
        if "intent_id" in intent and not intent.empty
        else "",
        "carried_intent_id": _safe_str(carried_target["intent_id"].iloc[0])
        if "intent_id" in carried_target and not carried_target.empty
        else "",
        "target_snapshot_sha256": _hash_frame(target),
        "planned_orders_sha256": _hash_frame(planned_orders),
        "data_bundle_sha256": data_bundle_sha256,
        "data_policy_id": data_policy_id,
        "evidence_set_id": evidence_set_id,
        "freeze_id": freeze_id,
        "release_sha256": release_sha256,
        "config_sha256": config_sha256,
        "known_at": known_at,
        "decision_at": decision_at,
        "decision_timing_version": decision_timing_version,
        "execution_window_start": execution_window_start,
        "previous_settlement_sha256": previous_settlement_sha256,
        "evidence_class": evidence_class,
        "blocks": list(blocks or []),
    }
    existing_plan = session / "plan_manifest.json"
    if existing_plan.exists():
        existing = _read_json(existing_plan)
        if not _same_immutable_payload(existing, plan):
            raise FileExistsError(f"immutable forward plan conflict: {existing_plan}")
        return session
    _atomic_frame(intent, session / "target_portfolio_intent.parquet")
    _atomic_frame(carried_target, session / "carried_target_portfolio_intent.parquet")
    _atomic_frame(planned_orders, session / "planned_orders.parquet")
    plan["created_at"] = _created_at()
    _write_json_immutable(existing_plan, plan)
    return session


def settle_forward_plan_v4(
    root: Path,
    *,
    planned_date: str,
    settlement_date: str,
    strategy_id: str,
    execution: pd.DataFrame,
    holdings: pd.DataFrame,
    cash: pd.DataFrame,
    daily_pnl: pd.DataFrame,
    operational_timeliness: str = "ON_TIME",
    corporate_actions: pd.DataFrame | list[Mapping[str, Any]] | None = None,
    split_ratios: Mapping[str, float] | None = None,
) -> Path:
    session = session_path(root, strategy_id, planned_date)
    plan_path = session / "plan_manifest.json"
    if not plan_path.exists():
        raise FileNotFoundError(f"forward plan is missing: {session}")
    plan = _read_json(plan_path)
    if plan.get("schema_version") != SCHEMA_VERSION:
        raise ForwardStateCorruptionError("unsupported forward plan schema")
    expected_exec = _safe_str(plan.get("expected_execution_date"))
    if expected_exec != settlement_date:
        raise ValueError(
            f"settlement date {settlement_date} does not match expected execution "
            f"date {plan.get('expected_execution_date')}"
        )
    plan_date_str = _safe_str(plan.get("plan_date"))
    if not plan_date_str or pd.Timestamp(settlement_date) <= pd.Timestamp(plan_date_str):
        raise ValueError("settlement must occur on a later trading session")
    assert_accounting_invariants(daily_pnl)
    normalized_actions, normalized_splits = _normalize_corporate_actions(
        corporate_actions, split_ratios, settlement_date
    )
    settlement: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "session_id": _safe_str(plan.get("session_id")),
        "plan_manifest_sha256": _file_sha256(plan_path),
        "settlement_date": settlement_date,
        "execution_sha256": _hash_frame(execution),
        "holdings_sha256": _hash_frame(holdings),
        "cash_sha256": _hash_frame(cash),
        "daily_pnl_sha256": _hash_frame(daily_pnl),
        "settlement_status": "T1_SETTLED",
        "operational_timeliness": operational_timeliness,
        "accounting_status": "PASS",
        "corporate_actions": normalized_actions,
        "split_ratios": normalized_splits,
    }
    settlement_path = session / "settlement_manifest.json"
    if settlement_path.exists():
        existing = _read_json(settlement_path)
        # An identical retry uses the first append time, never the retry clock.
        if (existing.get("operational_timeliness") == "LATE_SETTLEMENT"
                and operational_timeliness == "ON_TIME" and not _settled_in_window(existing)):
            settlement["operational_timeliness"] = "LATE_SETTLEMENT"
        if not _same_immutable_payload(existing, settlement):
            raise FileExistsError(f"forward settlement hash conflict: {session}")
        return session
    _atomic_frame(execution, session / "execution.parquet")
    _atomic_frame(holdings, session / "holdings.parquet")
    _atomic_frame(cash, session / "cash.parquet")
    _atomic_frame(daily_pnl, session / "daily_portfolio_pnl.parquet")
    settlement["created_at"] = _created_at()
    if operational_timeliness == "ON_TIME" and not _settled_in_window(settlement):
        settlement["operational_timeliness"] = "LATE_SETTLEMENT"
    _write_json_immutable(settlement_path, settlement)
    return session


def read_forward_target(session: Path) -> pd.DataFrame:
    plan = _read_json(session / "plan_manifest.json")
    action = plan.get("action")
    if action == "LIQUIDATE_TO_CASH":
        return _empty_target()
    filename = (
        "target_portfolio_intent.parquet"
        if action == "REBALANCE"
        else "carried_target_portfolio_intent.parquet"
    )
    path = session / filename
    return pd.read_parquet(path) if path.exists() else _empty_target()


def rebuild_forward_state(
    root: Path, strategy_id: str, capital_base: float = 1_000_000.0, *, persist_cache: bool = True
) -> ForwardState:
    """Replay all v4 sessions and validate the append-only chain."""
    strategy_root = root / f"strategy_id={strategy_id}"
    legacy = list(strategy_root.glob("trade_date=*/manifest.json"))
    if (strategy_root / "state.json").exists() or legacy:
        raise ForwardStateCorruptionError(
            "legacy paper_session/3.0 artifacts detected; use a versioned Forward 4.0 book root"
        )
    sessions = sorted(strategy_root.glob("trade_date=*/plan_manifest.json"))
    previous_settlement: str | None = None
    last_plan_date: str | None = None
    last_settled_date: str | None = None
    last_rebalance_date: str | None = None
    last_target_snapshot: str | None = None
    cash = float(capital_base)
    holdings: dict[str, float] = {}
    nav = float(capital_base)
    peak_nav = float(capital_base)
    avg_costs: dict[str, float] = {}
    holding_sessions: dict[str, int] = {}
    peak_prices: dict[str, float] = {}
    replay_rows: list[dict[str, Any]] = []
    pending_unsettled = False
    for plan_path in sessions:
        session = plan_path.parent
        plan = _read_json(plan_path)
        if plan.get("schema_version") != SCHEMA_VERSION:
            raise ForwardStateCorruptionError(f"unsupported forward plan schema: {plan_path}")
        if plan.get("previous_settlement_sha256") != previous_settlement:
            raise ForwardStateCorruptionError(f"forward session chain mismatch: {plan_path}")
        if pending_unsettled:
            raise ForwardStateCorruptionError(
                f"forward plan follows an unsettled plan: {plan_path}"
            )
        last_plan_date = _safe_str(plan.get("plan_date"))
        target = read_forward_target(session)
        if _hash_frame(target) != plan.get("target_snapshot_sha256"):
            raise ForwardStateCorruptionError(f"forward target hash mismatch: {session}")
        if "planned_orders_sha256" in plan:
            planned_path = session / "planned_orders.parquet"
            if not planned_path.exists():
                raise ForwardStateCorruptionError(
                    f"forward planned_orders hash mismatch: {planned_path}"
                )
            try:
                planned_frame = pd.read_parquet(planned_path)
            except Exception as exc:
                raise ForwardStateCorruptionError(
                    f"corrupt forward planned_orders artifact: {planned_path}: {exc}"
                ) from exc
            if _hash_frame(planned_frame) != plan.get("planned_orders_sha256"):
                raise ForwardStateCorruptionError(
                    f"forward planned_orders hash mismatch: {planned_path}"
                )
        if plan.get("action") in {"REBALANCE", "LIQUIDATE_TO_CASH"}:
            last_rebalance_date = _safe_str(plan.get("plan_date"))
            last_target_snapshot = _safe_str(plan.get("target_snapshot_sha256"))
        settlement_path = session / "settlement_manifest.json"
        if not settlement_path.exists():
            pending_unsettled = True
            continue
        pending_unsettled = False
        settlement = _read_json(settlement_path)
        if settlement.get("schema_version") != SCHEMA_VERSION:
            raise ForwardStateCorruptionError(
                f"unsupported forward settlement schema: {settlement_path}"
            )
        if settlement.get("session_id") != plan.get("session_id"):
            raise ForwardStateCorruptionError(f"forward settlement session mismatch: {session}")
        if settlement.get("settlement_date") != plan.get("expected_execution_date"):
            raise ForwardStateCorruptionError(f"forward settlement date mismatch: {session}")
        loaded_frames: dict[str, pd.DataFrame] = {}
        for filename, key in (
            ("execution.parquet", "execution_sha256"),
            ("holdings.parquet", "holdings_sha256"),
            ("cash.parquet", "cash_sha256"),
            ("daily_portfolio_pnl.parquet", "daily_pnl_sha256"),
        ):
            path = session / filename
            if not path.exists():
                raise ForwardStateCorruptionError(f"forward artifact hash mismatch: {path}")
            try:
                frame = pd.read_parquet(path)
            except Exception as exc:
                raise ForwardStateCorruptionError(
                    f"corrupt forward artifact: {path}: {exc}"
                ) from exc
            if _hash_frame(frame) != settlement.get(key):
                raise ForwardStateCorruptionError(f"forward artifact hash mismatch: {path}")
            loaded_frames[filename] = frame
        if settlement.get("plan_manifest_sha256") != _file_sha256(plan_path):
            raise ForwardStateCorruptionError(f"forward plan reference mismatch: {session}")
        execution_frame = loaded_frames["execution.parquet"]
        holdings_frame = loaded_frames["holdings.parquet"]
        cash_frame = loaded_frames["cash.parquet"]
        daily = loaded_frames["daily_portfolio_pnl.parquet"]
        try:
            assert_accounting_invariants(daily)
        except Exception as exc:
            raise ForwardStateCorruptionError(f"accounting invariant violated: {exc}") from exc

        prev_holdings = dict(holdings)
        # Apply persisted ex-date splits BEFORE replaying session execution so
        # same-day split + trade adjusts shares, avg_costs, and peak_prices in order.
        persisted_splits: dict[str, float] = {}
        raw_splits = settlement.get("split_ratios")
        if isinstance(raw_splits, Mapping):
            for code, raw_ratio in raw_splits.items():
                ratio = float(raw_ratio)
                if math.isfinite(ratio) and ratio > 0:
                    persisted_splits[str(code)] = ratio
        for item in settlement.get("corporate_actions", []) or []:
            if isinstance(item, Mapping):
                atype = _safe_str(item.get("action_type")).strip().lower()
                if atype in {"split", "reverse_split"}:
                    code = _safe_str(item.get("security_code", item.get("code", "")))
                    raw_ratio = item.get("split_ratio", 1.0)
                    ratio = float(raw_ratio) if raw_ratio is not None else 1.0
                    if code and math.isfinite(ratio) and ratio > 0 and code not in persisted_splits:
                        persisted_splits[code] = ratio
        for code, ratio in persisted_splits.items():
            if code in prev_holdings and prev_holdings[code] > 1e-12:
                prev_holdings[code] *= ratio
                if code in avg_costs and avg_costs[code] > 0:
                    avg_costs[code] /= ratio
                if code in peak_prices and peak_prices[code] > 0:
                    peak_prices[code] /= ratio

        traded_codes: set[str] = set()
        if not execution_frame.empty and {
            "security_code",
            "side",
            "filled_shares",
            "execution_price",
        }.issubset(execution_frame.columns):
            for exec_row in execution_frame.itertuples():
                status = _safe_str(getattr(exec_row, "execution_status", "")).upper()
                if status not in {"FILLED", "PARTIAL"}:
                    continue
                code = _safe_str(exec_row.security_code)
                side = _safe_str(exec_row.side).lower()
                filled_shares = float(getattr(exec_row, "filled_shares", 0.0) or 0.0)
                exec_price = float(getattr(exec_row, "execution_price", 0.0) or 0.0)
                if filled_shares > 0:
                    traded_codes.add(code)
                if side == "buy" and filled_shares > 0:
                    prev_sh = prev_holdings.get(code, 0.0)
                    prev_cost = avg_costs.get(code, exec_price)
                    new_sh = prev_sh + filled_shares
                    if new_sh > 0 and math.isfinite(exec_price) and exec_price > 0:
                        avg_costs[code] = (
                            prev_sh * prev_cost + filled_shares * exec_price
                        ) / new_sh
                        peak_prices[code] = max(peak_prices.get(code, exec_price), exec_price)
                    holding_sessions.setdefault(code, 0)
        latest_close_by_code: dict[str, float] = {}
        if not holdings_frame.empty:
            latest = holdings_frame[
                holdings_frame["trade_date"].eq(holdings_frame["trade_date"].max())
            ]
            holdings = {
                _safe_str(row.security_code): float(row.shares)
                for row in latest.itertuples()
                if float(row.shares) > 1e-12
            }
            if "close_price" in latest.columns:
                for row in latest.itertuples():
                    raw_px = getattr(row, "close_price", float("nan"))
                    if raw_px is not None and pd.notna(raw_px):
                        px = float(raw_px)
                        if math.isfinite(px) and px > 0:
                            latest_close_by_code[_safe_str(row.security_code)] = px
        else:
            holdings = {}
        for code in set(avg_costs) | set(holding_sessions) | set(peak_prices):
            if code not in holdings:
                avg_costs.pop(code, None)
                holding_sessions.pop(code, None)
                peak_prices.pop(code, None)
        for code, new_sh in holdings.items():
            prev_sh = prev_holdings.get(code, 0.0)
            if (
                prev_sh > 1e-12
                and code not in persisted_splits
                and code not in traded_codes
                and abs(new_sh / prev_sh - 1.0) > 1e-6
            ):
                ratio = new_sh / prev_sh
                if code in avg_costs and avg_costs[code] > 0:
                    avg_costs[code] /= ratio
                if code in peak_prices and peak_prices[code] > 0:
                    peak_prices[code] /= ratio
            holding_sessions[code] = holding_sessions.get(code, 0) + 1
            px = latest_close_by_code.get(code, 0.0)
            if px > 0:
                peak_prices[code] = max(peak_prices.get(code, px), px)
                avg_costs.setdefault(code, px)
        if not cash_frame.empty:
            cash = float(cash_frame.iloc[-1]["cash"])
        if not daily.empty:
            nav = float(daily.iloc[-1]["nav"])
            peak_nav = max(peak_nav, nav)
        previous_settlement = _file_sha256(settlement_path)
        last_settled_date = _safe_str(settlement.get("settlement_date"))
        replay_rows.extend(daily.to_dict(orient="records"))
    replay_sha = sha256_json(replay_rows)
    replayed = ForwardState(
        last_plan_date=last_plan_date,
        last_settled_date=last_settled_date,
        last_rebalance_date=last_rebalance_date,
        last_target_snapshot=last_target_snapshot,
        cash=cash,
        holdings=holdings,
        nav=nav,
        last_settlement_sha256=previous_settlement,
        replay_sha256=replay_sha,
        peak_nav=peak_nav,
        avg_costs=avg_costs,
        holding_sessions=holding_sessions,
        peak_prices=peak_prices,
    )
    cache_status = "REPLAYED"
    cache_path = strategy_root / "state_v3.json"
    if cache_path.exists():
        try:
            cached = _read_json(cache_path)
            comparable = {key: cached.get(key) for key in _CORE_STATE_KEYS}
            expected_all = asdict(replayed)
            expected = {key: expected_all.get(key) for key in _CORE_STATE_KEYS}
            if comparable != expected:
                cache_status = "CACHE_REBUILT"
        except (OSError, json.JSONDecodeError, TypeError, ForwardStateCorruptionError):
            cache_status = "CACHE_REBUILT"
    replayed = ForwardState(**{**asdict(replayed), "cache_status": cache_status})
    if persist_cache:
        _write_state_cache(root, strategy_id, replayed)
    return replayed


def _created_at() -> str:
    return datetime.now(timezone.utc).isoformat()


def _local(value: Any) -> pd.Timestamp:
    if not isinstance(value, str):
        raise ValueError("expected an ISO timestamp")
    ts = pd.Timestamp(datetime.fromisoformat(value))
    if ts.tzinfo is None:
        raise ValueError("ambiguous local time")
    return ts.tz_convert("Asia/Shanghai")


def _day(value: Any) -> pd.Timestamp:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("expected YYYY-MM-DD")
    day = pd.Timestamp(parsed)
    if day not in sessions(day, day, strict_coverage=True):
        raise ValueError("expected an XSHG session")
    return day


def _opening(day: pd.Timestamp) -> pd.Timestamp:
    return next_session(day).tz_localize("Asia/Shanghai") + pd.Timedelta(hours=9, minutes=30)


def _settled_in_window(settlement: Mapping[str, Any]) -> bool:
    try:
        day = _day(settlement["settlement_date"])
        close = day.tz_localize("Asia/Shanghai") + pd.Timedelta(hours=15)
        return bool(close <= _local(settlement["created_at"]) < _opening(day))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return False


def forward_exclusion(plan: Mapping[str, Any], settlement: Mapping[str, Any] | None) -> str:
    """Empty only for settled forward evidence. Recheck timestamps even on legacy ON_TIME rows."""
    if plan.get("plan_status") == "MISSED_FORWARD_SESSION":
        return "missed"
    try:
        day = _day(plan["plan_date"])
        opening = _opening(day)
        close = day.tz_localize("Asia/Shanghai") + pd.Timedelta(hours=15)
        decision = _local(plan["decision_at"])
        if (
            _day(plan["expected_execution_date"]).date() != opening.date()
            or _local(plan["execution_window_start"]) != opening
            or _local(plan["known_at"]) > decision
            or not close <= decision <= _local(plan["created_at"]) < opening
        ):
            return "invalid_or_late_plan"
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return "invalid_or_late_plan"
    if settlement is None:
        return "pending"
    if (
        settlement.get("operational_timeliness") != "ON_TIME"
        or settlement.get("settlement_date") != plan["expected_execution_date"]
        or not _settled_in_window(settlement)
    ):
        return "invalid_or_late_settlement"
    if plan.get("evidence_class") not in {"automated", "official"}:
        return "non_forward_book"
    if (
        plan.get("blocks") != []
        or plan.get("action") not in {"REBALANCE", "HOLD_LAST_TARGET", "LIQUIDATE_TO_CASH"}
        or plan.get("plan_status") not in {
            "READY", "CAPPED", "NOT_SCHEDULED", "NO_REBALANCE_HOLD",
            "EMPTY_SIGNAL_HOLD", "HOLD_NOT_SCHEDULED",
        }
        or settlement.get("accounting_status") != "PASS"
        or settlement.get("settlement_status") != "T1_SETTLED"
        or not plan.get("session_id")
        or settlement.get("session_id") != plan["session_id"]
    ):
        return "blocked"
    return ""


def load_forward_daily_pnl(
    root: Path,
    strategy_id: str,
    capital_base: float = 1_000_000.0,
    job_root: Path | None = None,
) -> pd.DataFrame:
    """Replay settled PnL and terminal jobs for the automated reviewer.

    Terminal ``DATA_BLOCKED``/``FAILED`` jobs have no session ledger by design,
    but they are still observed forward sessions for data-quality purposes.
    Include one synthetic, invalid row for each such job so outages cannot be
    hidden by filtering to successful PnL rows.
    """
    rebuild_forward_state(root, strategy_id, capital_base)
    strategy_root = root / f"strategy_id={strategy_id}"
    rows: list[pd.DataFrame] = []
    for plan_path in sorted(strategy_root.glob("trade_date=*/plan_manifest.json")):
        session = plan_path.parent
        settlement_path = session / "settlement_manifest.json"
        if not settlement_path.exists():
            continue
        plan = _read_json(plan_path)
        settlement = _read_json(settlement_path)
        frame = pd.read_parquet(session / "daily_portfolio_pnl.parquet").copy()
        frame["strategy_id"] = strategy_id
        frame["strategy_version"] = _safe_str(plan.get("strategy_version"))
        reason = forward_exclusion(plan, settlement)
        frame["valid_forward_session"] = not reason
        frame["forward_exclusion"] = reason
        frame["incident_code"] = ";".join(
            _safe_str(item) for item in (plan.get("blocks") or []) if item is not None
        )
        frame["accounting_status"] = _safe_str(settlement.get("accounting_status"), "BLOCK")
        rows.append(frame)
    if job_root is not None and job_root.exists():
        known_dates = {
            str(pd.Timestamp(value).date())
            for row in rows
            for value in row.get("trade_date", pd.Series(dtype="datetime64[ns]"))
        }
        for manifest_path in sorted(job_root.glob("job_id=*/manifest.json")):
            try:
                manifest = _read_json(manifest_path)
                status = _safe_str(manifest.get("status"))
                trade_date = manifest.get("trade_date") or manifest.get("target_date")
                if status not in {"DATA_BLOCKED", "FAILED"} or not trade_date:
                    continue
                date_key = str(pd.Timestamp(trade_date).date())
                if date_key in known_dates:
                    continue
                rows.append(
                    pd.DataFrame(
                        [
                            {
                                "trade_date": pd.Timestamp(date_key),
                                "net_return": 0.0,
                                "nav": float(capital_base),
                                "nav_open": float(capital_base),
                                "nav_close": float(capital_base),
                                "capital_usage": 0.0,
                                "fill_ratio": 0.0,
                                "data_valid": False,
                                "valid_forward_session": False,
                                "incident_code": f"{status}:{_safe_str(manifest.get('reason'))}",
                                "accounting_status": "BLOCK",
                            }
                        ]
                    )
                )
                known_dates.add(date_key)
            except (
                OSError,
                ValueError,
                TypeError,
                json.JSONDecodeError,
                ForwardStateCorruptionError,
            ):
                # A malformed terminal artifact is itself a hard observation;
                # do not make the reviewer crash while reading older jobs.
                continue
    if not rows:
        return pd.DataFrame()
    return (
        pd.concat(rows, ignore_index=True)
        .sort_values("trade_date", kind="mergesort")
        .reset_index(drop=True)
    )


def load_forward_state(
    root: Path, strategy_id: str, capital_base: float = 1_000_000.0
) -> ForwardState:
    """Always replay first; the cache is only used as a consistency hint."""
    return rebuild_forward_state(root, strategy_id, capital_base)


def _write_state_cache(root: Path, strategy_id: str, state: ForwardState) -> None:
    path = root / f"strategy_id={strategy_id}" / "state_v3.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {"schema_version": STATE_SCHEMA_VERSION, **asdict(state)})





__all__ = [
    "ForwardState",
    "ForwardStateCorruptionError",
    "PLAN_ACTIONS",
    "SCHEMA_VERSION",
    "load_forward_state",
    "load_forward_daily_pnl",
    "read_forward_target",
    "rebuild_forward_state",
    "settle_forward_plan_v4",
    "session_path",
    "write_forward_plan_v4",
]
