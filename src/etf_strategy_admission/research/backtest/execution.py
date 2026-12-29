"""Stage 3: order simulation, session settlement, and execution helpers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

import pandas as pd

from ...accounting import TargetWeightAccount
from ...accounting.target_weight import inject_ex_reference_prices
from ...execution import execute_rebalance
from ...models import ExecutionScenario

_TARGET_COLUMNS = ["trade_date", "security_code", "target_weight", "exposure_multiplier"]


def empty_target_df() -> pd.DataFrame:
    """Return an empty target-weight DataFrame with canonical columns."""
    return pd.DataFrame(columns=_TARGET_COLUMNS)


def new_target_weight_account(initial_capital: float) -> TargetWeightAccount:
    """Create a freshly funded TargetWeightAccount at initial_capital."""
    return TargetWeightAccount(
        capital_base=initial_capital,
        cash=initial_capital,
        holdings={},
        previous_nav=initial_capital,
        previous_cash=initial_capital,
    )


def _effective_open_prices(
    acc: TargetWeightAccount, open_prices: Mapping[str, float]
) -> dict[str, float]:
    eff: dict[str, float] = {}
    for code in set(acc.holdings) | set(open_prices):
        px = acc.effective_price(code, open_prices)
        if math.isfinite(px) and px > 0.0:
            eff[code] = px
    return eff


effective_open_prices = _effective_open_prices


def extract_day_prices(
    day_bars: pd.DataFrame,
) -> tuple[dict[str, float], dict[str, float]]:
    """Extract positive open and close price maps from a single session's bar panel."""
    open_prices = {
        str(r.security_code): float(r.open)
        for r in day_bars.itertuples(index=False)
        if pd.notna(getattr(r, "open", None))
        and math.isfinite(float(getattr(r, "open")))
        and float(getattr(r, "open")) > 0
    }
    close_prices = {
        str(r.security_code): float(r.close)
        for r in day_bars.itertuples(index=False)
        if pd.notna(getattr(r, "close", None))
        and math.isfinite(float(getattr(r, "close")))
        and float(getattr(r, "close")) > 0
    }
    return open_prices, close_prices


def settle_account_day(
    *,
    account: TargetWeightAccount,
    dt: pd.Timestamp,
    day_bars: pd.DataFrame,
    open_prices: Mapping[str, float],
    close_prices: Mapping[str, float],
    instruments: pd.DataFrame,
    corporate_actions: pd.DataFrame | None,
    should_execute: bool,
    target_weights: dict[str, float],
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    scenario: ExecutionScenario,
) -> tuple[dict[str, Any], pd.DataFrame]:
    """Run session start, corporate actions, delistings, optional rebalance, and day close."""
    account.on_session_start()
    if corporate_actions is not None:
        account.apply_corporate_actions(dt, corporate_actions)
    day_bars = inject_ex_reference_prices(
        day_bars, dt, corporate_actions, account.last_prices
    )
    account.apply_delistings(dt, instruments, open_prices)

    if should_execute:
        eff_open = _effective_open_prices(account, open_prices)
        nav_open = float(account.cash or 0.0) + sum(
            float(sh) * account.effective_price(c, open_prices)
            for c, sh in account.holdings.items()
        )
        exec_res = execute_rebalance(
            run_id=run_id,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            intent_id=f"{strategy_id}_{dt.date().isoformat()}",
            trade_date=dt,
            current_prices=eff_open,
            execution_bars=day_bars,
            target_weights=target_weights,
            current_holdings=account.holdings,
            cash=float(account.cash or 0.0),
            nav=nav_open,
            scenario=scenario,
            instrument_master=instruments,
            locked_shares=account.locked_shares,
        )
        account.apply_execution(
            exec_res.records,
            exec_res.cash_after,
            exec_res.holdings_after,
            instrument_master=instruments,
        )
        day_nav_row = account.close_day(
            dt,
            close_prices,
            target_weights,
            exec_res.records,
            exec_res.total_fees,
        )
        return day_nav_row, exec_res.records

    day_nav_row = account.close_day(
        dt,
        close_prices,
        target_weights,
        pd.DataFrame(),
        0.0,
    )
    return day_nav_row, pd.DataFrame()
