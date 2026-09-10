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

import pandas as pd

from etf_strategy_admission.paper_book import (
    PaperBookConfig,
    init_paper_book,
    replay_paper_book,
    settle_t1_session,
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

    daily_dates = sorted(daily["trade_date"].drop_duplicates())
    if len(daily_dates) < 2:
        raise ValueError("at least two DailyPnL dates are required for T/T+1 replay")
    if "scenario_id" not in daily.columns:
        raise ValueError("DailyPnL is missing scenario_id")
    scenarios = set(daily["scenario_id"].dropna().astype(str))
    selected_scenario = scenario_id or (next(iter(scenarios)) if len(scenarios) == 1 else None)
    if selected_scenario is None or selected_scenario not in scenarios:
        raise ValueError(
            "scenario_id must select exactly one DailyPnL scenario: "
            f"{sorted(scenarios)}"
        )
    for frame in (orders, execution, daily):
        if "scenario_id" in frame.columns:
            frame.drop(
                frame.index[frame["scenario_id"].astype(str) != selected_scenario],
                inplace=True,
            )
    if daily.empty:
        raise ValueError("selected scenario has no DailyPnL rows")

    profile = json.loads((strategy_root / "profile_snapshot.json").read_text(encoding="utf-8"))
    runtime = json.loads((strategy_root / "runtime_spec.json").read_text(encoding="utf-8"))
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

    for index in range(1, len(daily_dates)):
        t_date, settle_date = daily_dates[index - 1], daily_dates[index]
        write_t_session(
            output_root,
            trade_date=t_date.strftime("%Y-%m-%d"),
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            intent=grouped_intent.get(t_date, empty_intent),
            planned_orders=grouped_orders.get(settle_date, empty_orders),
            config_sha256=config.config_sha256,
        )
        settle_t1_session(
            output_root,
            trade_date=t_date.strftime("%Y-%m-%d"),
            strategy_id=strategy_id,
            execution=grouped_execution.get(settle_date, empty_execution),
            holdings=grouped_holdings.get(settle_date, empty_holdings),
            daily_pnl=grouped_daily[settle_date],
        )

    result = replay_paper_book(output_root)
    (output_root / "replay_result.json").write_text(
        json.dumps(result, indent=2, sort_keys=True), encoding="utf-8"
    )
    if result.get("status") != "PASS":
        raise RuntimeError(f"paper replay failed: {result}")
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
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
