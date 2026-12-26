"""Build an immutable T/T+1 paper book from one completed admission run.

The source run is read-only.  The builder refuses to reuse an existing output
root and fails closed when required ledgers, dates, or scenario keys are
missing.  It is a paper/replay adapter only; it never changes a strategy Card,
Decision, or lifecycle state.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pandas as pd

from etf_strategy_admission.artifacts import sha256_json
from etf_strategy_admission.core.io import load_strict_json
from etf_strategy_admission.paper_book import (
    PaperBookConfig,
    init_paper_book,
    replay_paper_book,
    settle_t1_session,
    write_forward_state,
    write_t_session,
)

REQUIRED_FILES = (
    "target_portfolio_intent.parquet",
    "order_ledger.parquet",
    "execution_board.parquet",
    "holdings.parquet",
    "daily_portfolio_pnl.parquet",
    "profile_snapshot.json",
    "runtime_spec.json",
)


def _filter_scenario(frame: pd.DataFrame, selected_scenario: str) -> pd.DataFrame:
    if "scenario_id" not in frame.columns:
        return frame
    mask = frame["scenario_id"].astype(str) == selected_scenario
    return frame.loc[mask].copy()


def _extract_holdings_map(holdings_frame: pd.DataFrame) -> dict[str, float]:
    if holdings_frame.empty or "security_code" not in holdings_frame.columns:
        return {}
    qty_col = next(
        (c for c in ("shares", "quantity", "position", "qty") if c in holdings_frame.columns),
        None,
    )
    if qty_col is None:
        return {}
    result: dict[str, float] = {}
    ordered = holdings_frame.sort_values("security_code", kind="mergesort")
    for row in ordered.itertuples(index=False):
        code = str(getattr(row, "security_code")).strip()
        qty = float(getattr(row, qty_col))
        if code and pd.notna(qty) and qty > 0:
            result[code] = qty
    return result


def build_paper_book(
    run_root: Path,
    *,
    strategy_id: str,
    strategy_version: str,
    output_root: Path,
    scenario_id: str | None = None,
) -> dict[str, object]:
    """Build and replay a paper book from a single strategy run."""
    strategy_root = run_root / "strategies" / strategy_id
    missing = [name for name in REQUIRED_FILES if not (strategy_root / name).exists()]
    if missing:
        raise FileNotFoundError(f"strategy run is missing required artifacts: {missing}")
    if output_root.exists():
        raise FileExistsError(f"paper output already exists: {output_root}")

    intent = pd.read_parquet(strategy_root / "target_portfolio_intent.parquet")
    orders = pd.read_parquet(strategy_root / "order_ledger.parquet")
    execution = pd.read_parquet(strategy_root / "execution_board.parquet")
    holdings = pd.read_parquet(strategy_root / "holdings.parquet")
    daily = pd.read_parquet(strategy_root / "daily_portfolio_pnl.parquet")
    for frame, column in (
        (intent, "as_of_date"),
        (orders, "trade_date"),
        (execution, "trade_date"),
        (holdings, "trade_date"),
        (daily, "trade_date"),
    ):
        if column not in frame.columns:
            raise ValueError(f"required date column missing: {column}")
        frame[column] = pd.to_datetime(frame[column], errors="coerce")
        if frame[column].isna().any():
            raise ValueError(f"invalid date in {column}")

    if "scenario_id" not in daily.columns:
        raise ValueError("DailyPnL is missing scenario_id")
    scenarios = sorted(set(daily["scenario_id"].dropna().astype(str)))
    selected_scenario = scenario_id or (scenarios[0] if len(scenarios) == 1 else None)
    if selected_scenario is None or selected_scenario not in scenarios:
        raise ValueError(f"scenario_id must select exactly one DailyPnL scenario: {scenarios}")

    # Isolate ALL ledgers by selected_scenario before computing daily_dates.
    intent = _filter_scenario(intent, selected_scenario)
    orders = _filter_scenario(orders, selected_scenario)
    execution = _filter_scenario(execution, selected_scenario)
    holdings = _filter_scenario(holdings, selected_scenario)
    daily = _filter_scenario(daily, selected_scenario)

    if daily.empty:
        raise ValueError("selected scenario has no DailyPnL rows")
    if daily["trade_date"].duplicated().any():
        raise ValueError(
            f"selected scenario {selected_scenario} has duplicate trade_date rows in DailyPnL"
        )
    daily_dates = sorted(daily["trade_date"].drop_duplicates())
    if len(daily_dates) < 2:
        raise ValueError("at least two DailyPnL dates are required for T/T+1 replay")

    profile = load_strict_json(strategy_root / "profile_snapshot.json")
    runtime = load_strict_json(strategy_root / "runtime_spec.json")
    config = PaperBookConfig(
        book_id=output_root.name,
        strategy_ids=(strategy_id,),
        profile_sha256=str(profile["sha256"]),
        runtime_sha256=str(runtime["card_sha256"]),
        execution_contract={
            "scenario_id": selected_scenario,
            "source_run_id": run_root.name,
            "execution_model": "next_open",
        },
        first_trade_date=daily_dates[0].strftime("%Y-%m-%d"),
    )
    init_paper_book(output_root, config)

    grouped_intent = {key: value.copy() for key, value in intent.groupby("as_of_date")}
    grouped_orders = {key: value.copy() for key, value in orders.groupby("trade_date")}
    grouped_execution = {key: value.copy() for key, value in execution.groupby("trade_date")}
    grouped_holdings = {key: value.copy() for key, value in holdings.groupby("trade_date")}
    grouped_daily = {key: value.copy() for key, value in daily.groupby("trade_date")}
    empty_intent = intent.iloc[0:0].copy()
    empty_orders = orders.iloc[0:0].copy()
    empty_execution = execution.iloc[0:0].copy()
    empty_holdings = holdings.iloc[0:0].copy()

    last_session_dir: Path | None = None
    last_t_date_str: str | None = None
    last_settle_date_str: str | None = None
    last_holdings_frame = empty_holdings
    last_daily_frame = daily.iloc[0:0].copy()

    for index in range(1, len(daily_dates)):
        t_date, settle_date = daily_dates[index - 1], daily_dates[index]
        t_date_str = t_date.strftime("%Y-%m-%d")
        settle_date_str = settle_date.strftime("%Y-%m-%d")
        write_t_session(
            output_root,
            trade_date=t_date_str,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            intent=grouped_intent.get(t_date, empty_intent),
            planned_orders=grouped_orders.get(settle_date, empty_orders),
            config_sha256=config.config_sha256,
        )
        cur_holdings = grouped_holdings.get(settle_date, empty_holdings)
        cur_daily = grouped_daily[settle_date]
        last_session_dir = settle_t1_session(
            output_root,
            trade_date=t_date_str,
            strategy_id=strategy_id,
            execution=grouped_execution.get(settle_date, empty_execution),
            holdings=cur_holdings,
            daily_pnl=cur_daily,
        )
        last_t_date_str = t_date_str
        last_settle_date_str = settle_date_str
        last_holdings_frame = cur_holdings
        last_daily_frame = cur_daily

    result = replay_paper_book(output_root)
    (output_root / "replay_result.json").write_text(
        json.dumps(result, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8"
    )
    if result.get("status") != "PASS":
        raise RuntimeError(f"paper replay failed: {result}")

    # Export paper_book_state/2.0 state.json for downstream inspection / handoff.
    last_row = last_daily_frame.iloc[-1]
    nav_val = float(last_row["nav"])
    if "cash" in last_daily_frame.columns and pd.notna(last_row["cash"]):
        cash_val = float(last_row["cash"])
    elif "market_value" in last_holdings_frame.columns and not last_holdings_frame.empty:
        cash_val = float(
            nav_val
            - pd.to_numeric(last_holdings_frame["market_value"], errors="coerce").fillna(0.0).sum()
        )
    else:
        cash_val = nav_val
    last_session_hash: str | None = None
    if last_session_dir is not None and (last_session_dir / "manifest.json").exists():
        last_manifest = load_strict_json(last_session_dir / "manifest.json")
        last_session_hash = sha256_json(last_manifest)
    state: dict[str, Any] = {
        "schema_version": "paper_book_state/2.0",
        "strategy_id": strategy_id,
        "scenario_id": selected_scenario,
        "cash": cash_val,
        "holdings": _extract_holdings_map(last_holdings_frame),
        "nav": nav_val,
        "last_planned_date": last_t_date_str,
        "last_settled_date": last_settle_date_str,
        "last_session_hash": last_session_hash,
    }
    write_forward_state(output_root, strategy_id, state)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--strategy-id", required=True)
    parser.add_argument("--strategy-version", required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--scenario-id", default=None)
    args = parser.parse_args()
    result = build_paper_book(
        args.run_root,
        strategy_id=args.strategy_id,
        strategy_version=args.strategy_version,
        output_root=args.output_root,
        scenario_id=args.scenario_id,
    )
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
