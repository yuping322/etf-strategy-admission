"""Stage 4: performance summary and atomic artifact writing (F-17)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd

from ...accounting import TargetWeightAccount, assert_accounting_invariants
from ...core.hashing import sha256_file as _core_sha256_file
from ...core.io import (
    atomic_write_parquet as _core_atomic_write_parquet,
)
from ...core.io import (
    atomic_write_text as _core_atomic_write_text,
)
from .weights import SubStrategyState


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via temp file + fsync + os.replace."""
    _core_atomic_write_text(path, text)


atomic_write_text = _atomic_write_text


def atomic_write_parquet(frame: pd.DataFrame, path: Path) -> None:
    """Atomically write a DataFrame as Parquet via temp file + os.replace (F-17)."""
    _core_atomic_write_parquet(path, frame, index=False)


def _sha256_file(path: Path) -> str:
    return _core_sha256_file(path)


sha256_file = _sha256_file


def _sum_fees(cash_df: pd.DataFrame) -> float:
    if cash_df.empty or "fees" not in cash_df.columns:
        return 0.0
    return float(pd.to_numeric(cash_df["fees"], errors="coerce").fillna(0.0).sum())


def compute_backtest_summary(
    *,
    run_id: str,
    portfolio_id: str,
    policy_path: Path,
    resolved_basis: str,
    start_str: str,
    end_str: str,
    trading_days: int,
    initial_capital: float,
    pnl_df: pd.DataFrame,
    cash_df: pd.DataFrame,
    sub_states: list[SubStrategyState],
    breach_count: int,
) -> dict[str, Any]:
    """Build the result JSON payload comparing net fees against independent shadow fees."""
    final_nav = float(pnl_df["nav"].iloc[-1]) if not pnl_df.empty else initial_capital
    net_fees = _sum_fees(cash_df)
    weighted_independent_fees = sum(
        state.weight * _sum_fees(state.account.cash_frame()) for state in sub_states
    )
    return {
        "schema_version": "portfolio_backtest_result/1.0",
        "run_id": run_id,
        "portfolio_id": portfolio_id,
        "policy_sha256": _sha256_file(policy_path),
        "price_basis": resolved_basis,
        "start_date": start_str,
        "end_date": end_str,
        "trading_days": trading_days,
        "initial_capital": initial_capital,
        "final_nav": round(final_nav, 4),
        "total_return": round(final_nav / initial_capital - 1.0, 6),
        "net_fees": round(net_fees, 4),
        "weighted_independent_fees": round(weighted_independent_fees, 4),
        "fee_savings": round(weighted_independent_fees - net_fees, 4),
        "breach_count": breach_count,
        "status": "PASS",
    }


def render_backtest_report(result_payload: dict[str, Any]) -> str:
    """Render the human-readable Markdown summary for a portfolio backtest run."""
    return (
        f"# Portfolio Backtest Report: {result_payload['portfolio_id']}\n\n"
        f"- Run ID: `{result_payload['run_id']}`\n"
        f"- Window: `{result_payload['start_date']}` to `{result_payload['end_date']}` "
        f"({result_payload['trading_days']} trading days)\n"
        f"- Price Basis: `{result_payload['price_basis']}`\n"
        f"- Final NAV: `{result_payload['final_nav']}` "
        f"(Total Return: `{result_payload['total_return']:.2%}`)\n"
        f"- Net Execution Fees: `{result_payload['net_fees']}` vs "
        f"Weighted Independent Fees: `{result_payload['weighted_independent_fees']}` "
        f"(Fee Savings: `{result_payload['fee_savings']}`)\n"
        f"- Risk Breaches Recorded: `{result_payload['breach_count']}`\n"
    )


def write_backtest_artifacts(
    *,
    run_dir: Path,
    run_id: str,
    portfolio_id: str,
    policy_path: Path,
    resolved_basis: str,
    start_str: str,
    end_str: str,
    trading_days: int,
    initial_capital: float,
    account: TargetWeightAccount,
    sub_states: list[SubStrategyState],
    target_records: list[dict[str, Any]],
    breach_records: list[dict[str, Any]],
    exec_frames: list[pd.DataFrame],
) -> dict[str, Any]:
    """Validate accounting invariants and atomically persist all backtest artifacts."""
    if run_dir.exists():
        raise FileExistsError(f"portfolio backtest run directory already exists: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=False)

    target_df = (
        pd.DataFrame(target_records)
        if target_records
        else pd.DataFrame(
            columns=[
                "trade_date",
                "security_code",
                "target_weight",
                "exposure_multiplier",
                "raw_weight",
                "status",
            ]
        )
    )
    breach_df = (
        pd.DataFrame(breach_records)
        if breach_records
        else pd.DataFrame(
            columns=["trade_date", "rule_id", "scope", "observed_weight", "limit_weight", "action"]
        )
    )
    exec_df = pd.concat(exec_frames, ignore_index=True) if exec_frames else pd.DataFrame()
    holdings_df = account.holdings_frame()
    cash_df = account.cash_frame()
    pnl_df = account.daily_pnl()
    if not pnl_df.empty:
        assert_accounting_invariants(pnl_df, cash_ledger=cash_df, holdings=holdings_df)

    atomic_write_parquet(target_df, run_dir / "portfolio_target.parquet")
    atomic_write_parquet(breach_df, run_dir / "risk_breaches.parquet")
    atomic_write_parquet(exec_df, run_dir / "execution.parquet")
    atomic_write_parquet(holdings_df, run_dir / "holdings.parquet")
    atomic_write_parquet(cash_df, run_dir / "cash.parquet")
    atomic_write_parquet(pnl_df, run_dir / "daily_portfolio_pnl.parquet")

    result_payload = compute_backtest_summary(
        run_id=run_id,
        portfolio_id=portfolio_id,
        policy_path=policy_path,
        resolved_basis=resolved_basis,
        start_str=start_str,
        end_str=end_str,
        trading_days=trading_days,
        initial_capital=initial_capital,
        pnl_df=pnl_df,
        cash_df=cash_df,
        sub_states=sub_states,
        breach_count=len(breach_records),
    )
    _atomic_write_text(
        run_dir / "result.json",
        json.dumps(result_payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
    )
    _atomic_write_text(run_dir / "report.md", render_backtest_report(result_payload))

    files_manifest = {
        f.name: _sha256_file(f)
        for f in sorted(run_dir.iterdir())
        if f.is_file() and f.name != "manifest.json" and not f.name.startswith(".")
    }
    _atomic_write_text(
        run_dir / "manifest.json",
        json.dumps(
            {
                "schema_version": "portfolio_backtest_manifest/1.0",
                "run_id": run_id,
                "portfolio_id": portfolio_id,
                "files": files_manifest,
            },
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n",
    )
    return {**result_payload, "run_dir": str(run_dir)}
