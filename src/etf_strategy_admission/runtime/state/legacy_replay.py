"""Isolated legacy paper session (v1/v2/v3) persistence and replay."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from ...artifacts import sha256_json, write_json
from ...core.hashing import hash_frame_canonical as _hash_frame


def write_paper_session(
    book_root: Path,
    *,
    trade_date: str,
    strategy_id: str,
    strategy_version: str,
    intent: pd.DataFrame,
    planned_orders: pd.DataFrame,
    config_sha256: str,
) -> Path:
    """Write a frozen paper session; same hash is idempotent, other hash conflicts."""
    session = book_root / f"strategy_id={strategy_id}" / f"trade_date={trade_date}"
    manifest = {
        "schema_version": "paper_session/1.0",
        "trade_date": trade_date,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "config_sha256": config_sha256,
        "intent_sha256": _hash_frame(intent),
        "planned_orders_sha256": _hash_frame(planned_orders),
    }
    manifest_hash = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    manifest["session_sha256"] = manifest_hash
    if session.exists():
        existing_path = session / "manifest.json"
        existing = (
            json.loads(existing_path.read_text(encoding="utf-8")) if existing_path.exists() else {}
        )
        if existing.get("session_sha256") == manifest_hash:
            return session
        raise FileExistsError(f"paper session hash conflict: {session}")
    staging = (
        book_root
        / ".staging"
        / f"{strategy_id}_{trade_date}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    )
    staging.mkdir(parents=True, exist_ok=False)
    try:
        intent.to_parquet(staging / "target_portfolio_intent.parquet", index=False)
        planned_orders.to_parquet(staging / "planned_orders.parquet", index=False)
        temporary = staging / f".manifest.json.{uuid.uuid4().hex[:8]}.writing"
        temporary.write_text(
            json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8"
        )
        os.replace(temporary, staging / "manifest.json")
        session.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging, session)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return session


@dataclass(frozen=True)
class PaperBookConfig:
    book_id: str
    strategy_ids: tuple[str, ...]
    profile_sha256: str
    runtime_sha256: str
    execution_contract: dict[str, Any]
    first_trade_date: str | None = None
    schema_version: str = "paper_book_config/1.0"

    @property
    def config_sha256(self) -> str:
        return sha256_json(
            {
                "book_id": self.book_id,
                "strategy_ids": self.strategy_ids,
                "profile_sha256": self.profile_sha256,
                "runtime_sha256": self.runtime_sha256,
                "execution_contract": self.execution_contract,
                "first_trade_date": self.first_trade_date,
                "schema_version": self.schema_version,
            }
        )


def init_paper_book(root: Path, config: PaperBookConfig) -> Path:
    """Create or verify a frozen paper-book contract."""
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = root / "book_config.json"
    payload = {
        "schema_version": config.schema_version,
        "book_id": config.book_id,
        "strategy_ids": list(config.strategy_ids),
        "profile_sha256": config.profile_sha256,
        "runtime_sha256": config.runtime_sha256,
        "execution_contract": config.execution_contract,
        "first_trade_date": config.first_trade_date,
        "config_sha256": config.config_sha256,
    }
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("config_sha256") != config.config_sha256:
            raise FileExistsError(f"paper book contract conflict: {root}")
        return path
    write_json(path, payload)
    return path


def write_t_session(
    root: Path,
    *,
    trade_date: str,
    strategy_id: str,
    strategy_version: str,
    intent: pd.DataFrame,
    planned_orders: pd.DataFrame,
    config_sha256: str,
) -> Path:
    """Persist the T decision and planned orders idempotently."""
    session = _session_path(root, trade_date, strategy_id)
    session.mkdir(parents=True, exist_ok=True)
    manifest_path = session / "manifest.json"
    intent_hash = _hash_frame(intent)
    orders_hash = _hash_frame(planned_orders)
    payload = {
        "schema_version": "paper_session/2.0",
        "trade_date": trade_date,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "config_sha256": config_sha256,
        "intent_sha256": intent_hash,
        "planned_orders_sha256": orders_hash,
        "phase": "T_PLANNED",
    }
    if manifest_path.exists():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        for key in (
            "strategy_id",
            "strategy_version",
            "config_sha256",
            "intent_sha256",
            "planned_orders_sha256",
        ):
            if existing.get(key) != payload[key]:
                raise FileExistsError(f"paper T-session hash conflict: {session}")
        return session
    _atomic_frame(intent, session / "target_portfolio_intent.parquet")
    _atomic_frame(planned_orders, session / "planned_orders.parquet")
    write_json(manifest_path, payload)
    return session


def settle_t1_session(
    root: Path,
    *,
    trade_date: str,
    strategy_id: str,
    execution: pd.DataFrame,
    holdings: pd.DataFrame,
    daily_pnl: pd.DataFrame,
    execution_sha256: str | None = None,
) -> Path:
    """Attach the next-session execution and close the T/T+1 session."""
    session = _session_path(root, trade_date, strategy_id)
    manifest_path = session / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"T session is missing: {session}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("phase") == "T1_SETTLED":
        expected = manifest.get("execution_sha256")
        actual = execution_sha256 or _hash_frame(execution)
        if expected == actual:
            return session
        raise FileExistsError(f"paper T+1 hash conflict: {session}")
    if manifest.get("phase") != "T_PLANNED":
        raise RuntimeError(f"invalid paper session phase: {manifest.get('phase')}")
    actual_execution_hash = execution_sha256 or _hash_frame(execution)
    _atomic_frame(execution, session / "execution.parquet")
    _atomic_frame(holdings, session / "holdings.parquet")
    _atomic_frame(daily_pnl, session / "daily_portfolio_pnl.parquet")
    manifest.update(
        {
            "execution_sha256": actual_execution_hash,
            "holdings_sha256": _hash_frame(holdings),
            "daily_pnl_sha256": _hash_frame(daily_pnl),
            "phase": "T1_SETTLED",
        }
    )
    write_json(manifest_path, manifest)
    return session


def _verify_book_config(root: Path, issues: list[str]) -> None:
    config_path = root / "book_config.json"
    if not config_path.exists():
        return
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        issues.append(f"corrupt_book_config:{config_path}")
        return
    expected = sha256_json(
        {
            "book_id": raw.get("book_id"),
            "strategy_ids": list(raw.get("strategy_ids") or []),
            "profile_sha256": raw.get("profile_sha256"),
            "runtime_sha256": raw.get("runtime_sha256"),
            "execution_contract": raw.get("execution_contract"),
            "first_trade_date": raw.get("first_trade_date"),
            "schema_version": raw.get("schema_version"),
        }
    )
    if raw.get("config_sha256") != expected:
        issues.append(f"book_config_hash_mismatch:{config_path}")


def replay_paper_book(root: Path) -> dict[str, Any]:
    """
    Replay settled daily PnL per strategy in date order and reconcile NAV, cash, config & chain.
    """
    sessions = sorted(root.glob("strategy_id=*/trade_date=*/manifest.json"))
    rows_by_strategy: dict[str, list[pd.DataFrame]] = {}
    config_hash_by_strategy: dict[str, str] = {}
    prev_session_hash_by_strategy: dict[str, str | None] = {}
    settled_count = 0
    issues: list[str] = []
    _verify_book_config(root, issues)

    for manifest_path in sessions:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            issues.append(f"corrupt_manifest:{manifest_path.parent}")
            continue
        sid = str(
            manifest.get("strategy_id")
            or manifest_path.parent.parent.name.removeprefix("strategy_id=")
        )
        cfg_hash = manifest.get("config_sha256")
        if not cfg_hash or not isinstance(cfg_hash, str):
            issues.append(f"missing_config_sha256:{manifest_path.parent}")
        else:
            prev_cfg = config_hash_by_strategy.get(sid)
            if prev_cfg is None:
                config_hash_by_strategy[sid] = cfg_hash
            elif prev_cfg != cfg_hash:
                issues.append(f"config_sha256_mismatch:{manifest_path.parent}")

        if "previous_session_sha256" in manifest:
            expected_prev = prev_session_hash_by_strategy.get(sid)
            if manifest.get("previous_session_sha256") != expected_prev:
                issues.append(f"session_hash_chain_mismatch:{manifest_path.parent}")

        if manifest.get("phase") != "T1_SETTLED":
            issues.append(f"unsettled:{manifest_path.parent}")
            continue
        pnl_path = manifest_path.parent / "daily_portfolio_pnl.parquet"
        if not pnl_path.exists():
            issues.append(f"missing_daily_pnl:{manifest_path.parent}")
            continue
        frame = pd.read_parquet(pnl_path)
        actual_hash = _hash_frame(frame)
        if actual_hash != manifest.get("daily_pnl_sha256"):
            issues.append(f"daily_pnl_hash_mismatch:{manifest_path.parent}")
        for filename, key in (
            ("target_portfolio_intent.parquet", "intent_sha256"),
            ("planned_orders.parquet", "planned_orders_sha256"),
            ("execution.parquet", "execution_sha256"),
            ("holdings.parquet", "holdings_sha256"),
        ):
            path = manifest_path.parent / filename
            if not path.exists():
                issues.append(f"missing_{filename}:{manifest_path.parent}")
            elif _hash_frame(pd.read_parquet(path)) != manifest.get(key):
                issues.append(f"{key}_mismatch:{manifest_path.parent}")

        # Verify cash.parquet integrity and non-negative finite cash when present/expected
        cash_path = manifest_path.parent / "cash.parquet"
        if "cash_sha256" in manifest or cash_path.exists():
            if not cash_path.exists():
                issues.append(f"missing_cash.parquet:{manifest_path.parent}")
            else:
                cash_frame = pd.read_parquet(cash_path)
                if "cash_sha256" in manifest and _hash_frame(cash_frame) != manifest.get(
                    "cash_sha256"
                ):
                    issues.append(f"cash_sha256_mismatch:{manifest_path.parent}")
                if "cash" in cash_frame.columns and not cash_frame.empty:
                    cash_vals = pd.to_numeric(cash_frame["cash"], errors="coerce")
                    if (
                        cash_vals.isna().any()
                        or not cash_vals.map(math.isfinite).all()
                        or (cash_vals < -1e-9).any()
                    ):
                        issues.append(f"invalid_cash:{manifest_path.parent}")

        prev_session_hash_by_strategy[sid] = sha256_json(manifest)
        if not frame.empty:
            rows_by_strategy.setdefault(sid, []).append(frame)
            settled_count += 1

    if not rows_by_strategy:
        return {
            "status": "BLOCK" if issues else "EMPTY",
            "sessions": len(sessions),
            "issues": issues,
        }
    tolerance = 1e-10
    per_strategy: dict[str, dict[str, Any]] = {}
    max_diff = 0.0
    for sid, strat_rows in sorted(rows_by_strategy.items()):
        combined = pd.concat(strat_rows, ignore_index=True)
        combined["trade_date"] = pd.to_datetime(combined["trade_date"])
        combined = combined.sort_values("trade_date", kind="mergesort").reset_index(drop=True)
        returns = pd.to_numeric(combined["net_return"], errors="coerce")
        nav_opens = pd.to_numeric(combined["nav_open"], errors="coerce")
        navs = pd.to_numeric(combined["nav"], errors="coerce")

        has_invalid_return = bool(
            returns.isna().any() or not returns.map(lambda v: math.isfinite(float(v))).all()
        )
        if has_invalid_return:
            issues.append(
                f"invalid_net_return:{sid}" if len(rows_by_strategy) > 1 else "invalid_net_return"
            )
        if (
            nav_opens.isna().any()
            or navs.isna().any()
            or not nav_opens.map(lambda v: math.isfinite(float(v))).all()
            or not navs.map(lambda v: math.isfinite(float(v))).all()
            or (nav_opens <= 0).any()
        ):
            issues.append(
                f"invalid_nav_values:{sid}" if len(rows_by_strategy) > 1 else "invalid_nav_values"
            )
        else:
            if not has_invalid_return:
                prev_nav: float | None = None
                for idx in range(len(combined)):
                    n_open = float(nav_opens.iloc[idx])
                    n_close = float(navs.iloc[idx])
                    ret = float(returns.iloc[idx])
                    expected_nav = n_open * (1.0 + ret)
                    step_tol = max(tolerance, tolerance * abs(n_open))
                    if abs(n_close - expected_nav) > step_tol:
                        issues.append(
                            f"nav_step_recursion_mismatch:{sid}"
                            if len(rows_by_strategy) > 1
                            else "nav_step_recursion_mismatch"
                        )
                        break
                    if prev_nav is not None and abs(n_open - prev_nav) > max(
                        tolerance, tolerance * abs(prev_nav)
                    ):
                        issues.append(
                            f"nav_continuity_mismatch:{sid}"
                            if len(rows_by_strategy) > 1
                            else "nav_continuity_mismatch"
                        )
                        break
                    prev_nav = n_close

        if "cash" in combined.columns:
            pnl_cash = pd.to_numeric(combined["cash"], errors="coerce")
            if (
                pnl_cash.isna().any()
                or not pnl_cash.map(lambda v: math.isfinite(float(v))).all()
                or (pnl_cash < -1e-9).any()
            ):
                issues.append(
                    f"invalid_daily_pnl_cash:{sid}"
                    if len(rows_by_strategy) > 1
                    else "invalid_daily_pnl_cash"
                )

        replay_nav = float("nan") if has_invalid_return else float((1.0 + returns).prod())
        nav_open_first = float(nav_opens.iloc[0]) if not nav_opens.empty else float("nan")
        reported_nav = (
            float(navs.iloc[-1] / nav_open_first)
            if pd.notna(nav_open_first) and nav_open_first > 0 and pd.notna(navs.iloc[-1])
            else float("nan")
        )
        diff = abs(replay_nav - reported_nav)
        if not pd.notna(diff) or diff > tolerance:
            issues.append(
                f"nav_replay_mismatch:{sid}" if len(rows_by_strategy) > 1 else "nav_replay_mismatch"
            )
        if pd.notna(diff):
            max_diff = max(max_diff, diff)
        per_strategy[sid] = {
            "settled_sessions": len(strat_rows),
            "replay_nav_multiple": replay_nav,
            "reported_nav_multiple": reported_nav,
            "max_abs_difference": diff,
        }
    first_summary = next(iter(per_strategy.values()))
    return {
        "status": "PASS" if not issues else "BLOCK",
        "sessions": len(sessions),
        "settled_sessions": settled_count,
        "replay_nav_multiple": first_summary["replay_nav_multiple"],
        "reported_nav_multiple": first_summary["reported_nav_multiple"],
        "max_abs_difference": max_diff,
        "strategies": per_strategy,
        "issues": issues,
    }


def _session_path(root: Path, trade_date: str, strategy_id: str) -> Path:
    return root / f"strategy_id={strategy_id}" / f"trade_date={trade_date}"


def _atomic_frame(frame: pd.DataFrame, path: Path) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.writing")
    try:
        frame.to_parquet(temporary, index=False)
        os.replace(temporary, path)
    except Exception:
        if temporary.exists():
            temporary.unlink(missing_ok=True)
        raise


# Forward paper uses a separate schema and state machine.  The historical
# replay functions above remain read-only compatible with paper_session/2.0.
def forward_state(root: Path, strategy_id: str) -> dict[str, Any]:
    strategy_root = root / f"strategy_id={strategy_id}"
    path = strategy_root / "state.json"
    if not path.exists():
        existing_sessions = list(strategy_root.glob("trade_date=*/manifest.json"))
        if existing_sessions:
            raise FileNotFoundError(
                f"paper book state.json is missing for strategy with existing sessions: "
                f"{strategy_root}"
            )
        return {
            "schema_version": "paper_book_state/2.0",
            "cash": 1_000_000.0,
            "holdings": {},
            "nav": 1_000_000.0,
            "last_settled_date": None,
            "last_session_hash": None,
        }
    return json.loads(path.read_text(encoding="utf-8"))


def write_forward_state(root: Path, strategy_id: str, state: dict[str, Any]) -> None:
    path = root / f"strategy_id={strategy_id}" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, state)


def write_forward_plan(
    root: Path,
    *,
    trade_date: str,
    strategy_id: str,
    strategy_version: str,
    intent: pd.DataFrame,
    planned_orders: pd.DataFrame,
    config_sha256: str,
    bundle_sha256: str,
    registry_sha256: str,
    release_sha256: str,
    status: str = "PASS",
    blocks: list[str] | None = None,
) -> Path:
    """Write an immutable T_PLANNED forward session (paper_session/3.0)."""
    session = _session_path(root, trade_date, strategy_id)
    session.mkdir(parents=True, exist_ok=True)
    manifest_path = session / "manifest.json"
    intent_hash = _hash_frame(intent)
    orders_hash = _hash_frame(planned_orders)
    state = forward_state(root, strategy_id)
    previous = state.get("last_session_hash")
    payload = {
        "schema_version": "paper_session/3.0",
        "trade_date": trade_date,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "config_sha256": config_sha256,
        "bundle_sha256": bundle_sha256,
        "registry_sha256": registry_sha256,
        "release_sha256": release_sha256,
        "intent_sha256": intent_hash,
        "planned_orders_sha256": orders_hash,
        "previous_session_sha256": previous,
        "phase": "T_PLANNED",
        "status": status,
        "blocks": list(blocks or []),
    }
    if manifest_path.exists():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        keys = tuple(key for key in payload if key not in {"previous_session_sha256"})
        if any(existing.get(key) != payload[key] for key in keys):
            raise FileExistsError(f"forward paper session hash conflict: {session}")
        return session
    _atomic_frame(intent, session / "target_portfolio_intent.parquet")
    _atomic_frame(planned_orders, session / "planned_orders.parquet")
    write_json(manifest_path, payload)
    # Planning is deliberately not settlement: cash/holdings remain unchanged.
    state["last_planned_date"] = trade_date
    write_forward_state(root, strategy_id, state)
    return session


def settle_forward_plan(
    root: Path,
    *,
    planned_date: str,
    settlement_date: str,
    strategy_id: str,
    execution: pd.DataFrame,
    holdings: pd.DataFrame,
    cash: pd.DataFrame,
    daily_pnl: pd.DataFrame,
    state: dict[str, Any],
) -> Path:
    """Attach T+1 open/close settlement and atomically advance the book."""
    session = _session_path(root, planned_date, strategy_id)
    manifest_path = session / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"forward T session is missing: {session}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    execution_hash = _hash_frame(execution)
    if manifest.get("phase") == "T1_SETTLED":
        if manifest.get("execution_sha256") == execution_hash:
            return session
        raise FileExistsError(f"forward settlement hash conflict: {session}")
    if manifest.get("phase") != "T_PLANNED":
        raise RuntimeError(f"invalid forward paper phase: {manifest.get('phase')}")
    _atomic_frame(execution, session / "execution.parquet")
    _atomic_frame(holdings, session / "holdings.parquet")
    _atomic_frame(cash, session / "cash.parquet")
    _atomic_frame(daily_pnl, session / "daily_portfolio_pnl.parquet")
    manifest.update(
        {
            "settlement_date": settlement_date,
            "execution_sha256": execution_hash,
            "holdings_sha256": _hash_frame(holdings),
            "cash_sha256": _hash_frame(cash),
            "daily_pnl_sha256": _hash_frame(daily_pnl),
            "phase": "T1_SETTLED",
        }
    )
    write_json(manifest_path, manifest)
    state = dict(state)
    state.update(
        {
            "last_settled_date": settlement_date,
            "last_session_hash": sha256_json(manifest),
        }
    )
    write_forward_state(root, strategy_id, state)
    return session
