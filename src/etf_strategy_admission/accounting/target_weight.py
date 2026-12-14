"""Target-weight portfolio accounting."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

import pandas as pd


@dataclass
class TargetWeightAccount:
    capital_base: float = 1_000_000.0
    cash: float | None = None
    previous_cash: float | None = None
    holdings: dict[str, float] = field(default_factory=dict)
    last_prices: dict[str, float] = field(default_factory=dict)
    previous_nav: float | None = None
    rows: list[dict[str, object]] = field(default_factory=list)
    holding_rows: list[dict[str, object]] = field(default_factory=list)
    cash_rows: list[dict[str, object]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.cash is None:
            self.cash = self.capital_base
        if self.previous_nav is None:
            self.previous_nav = self.capital_base
        if self.previous_cash is None:
            self.previous_cash = float(self.cash)

    def apply_execution(
        self, records: pd.DataFrame, cash_after: float, holdings_after: Mapping[str, float]
    ) -> None:
        self.previous_cash = float(self.cash or 0.0)
        self.cash = float(cash_after)
        self.holdings = {
            str(key): float(value) for key, value in holdings_after.items() if float(value) > 1e-12
        }

    def effective_price(self, code: str, prices: Mapping[str, float]) -> float:
        raw = prices.get(code)
        if raw is not None and pd.notna(raw):
            price = float(raw)
            if math.isfinite(price) and price > 0:
                return price
        return float(self.last_prices.get(code, 0.0))

    def close_day(
        self,
        trade_date: pd.Timestamp,
        close_prices: Mapping[str, float],
        target_weights: Mapping[str, float],
        execution: pd.DataFrame,
        total_fees: float,
    ) -> dict[str, object]:
        for code, raw in close_prices.items():
            if raw is not None and pd.notna(raw):
                price = float(raw)
                if math.isfinite(price) and price > 0:
                    self.last_prices[str(code)] = price
        market_value = sum(
            shares * self.effective_price(code, close_prices)
            for code, shares in self.holdings.items()
        )
        nav = float(self.cash or 0.0) + market_value
        previous = float(self.previous_nav or self.capital_base)
        net_return = nav / previous - 1.0 if previous else 0.0
        fees = float(total_fees)
        gross_return = net_return + fees / previous if previous else net_return
        invested = market_value
        usage = invested / nav if nav else 0.0
        target_total = float(sum(float(value) for value in target_weights.values()))
        drift = 0.0
        for code in set(self.holdings) | set(target_weights):
            price = self.effective_price(code, close_prices)
            actual_weight = self.holdings.get(code, 0.0) * price / nav if nav else 0.0
            drift = max(drift, abs(actual_weight - float(target_weights.get(code, 0.0))))
            raw_close = close_prices.get(code)
            recorded_close = (
                float(raw_close)
                if raw_close is not None and pd.notna(raw_close)
                else (price if price > 0 else float("nan"))
            )
            self.holding_rows.append(
                {
                    "trade_date": trade_date,
                    "security_code": code,
                    "shares": self.holdings.get(code, 0.0),
                    "close_price": recorded_close,
                    "market_value": self.holdings.get(code, 0.0) * price,
                    "actual_weight": actual_weight,
                    "target_weight": float(target_weights.get(code, 0.0)),
                    "weight_drift": actual_weight - float(target_weights.get(code, 0.0)),
                }
            )
        filled_notional = float(execution["filled_notional"].sum()) if not execution.empty else 0.0
        requested_notional = (
            float(execution["requested_notional"].sum()) if not execution.empty else 0.0
        )
        row = {
            "trade_date": trade_date,
            "nav_open": previous,
            "nav_close": nav,
            "gross_return": gross_return,
            "commission_return": -float(execution["commission"].sum()) / previous
            if not execution.empty and previous
            else 0.0,
            "exchange_fee_return": -float(execution["exchange_fee"].sum()) / previous
            if not execution.empty and previous
            else 0.0,
            "tax_return": -float(execution["tax"].sum()) / previous
            if not execution.empty and previous
            else 0.0,
            "slippage_return": -float(execution["slippage_cost"].sum()) / previous
            if not execution.empty and previous
            else 0.0,
            "impact_return": -float(execution["impact_cost"].sum()) / previous
            if not execution.empty and previous
            else 0.0,
            "premium_discount_return": -float(execution["premium_discount_cost"].sum()) / previous
            if not execution.empty and previous
            else 0.0,
            "net_return": net_return,
            "capital_invested": invested,
            "capital_allocated": self.capital_base,
            "capital_usage": usage,
            "cash_weight": float(self.cash or 0.0) / nav if nav else 1.0,
            "target_gross_exposure": target_total,
            "actual_gross_exposure": usage,
            "actual_target_drift": drift,
            "target_tracking_error": drift,
            "entry_turnover": float(
                execution.loc[execution["side"].eq("buy"), "filled_notional"].sum()
            )
            / previous
            if not execution.empty and previous
            else 0.0,
            "exit_turnover": float(
                execution.loc[execution["side"].eq("sell"), "filled_notional"].sum()
            )
            / previous
            if not execution.empty and previous
            else 0.0,
            "requested_notional": requested_notional,
            "filled_notional": filled_notional,
            "fill_ratio": (
                min(1.0, filled_notional / requested_notional) if requested_notional else 1.0
            ),
            "gross_turnover": filled_notional / previous if previous else 0.0,
            "active_positions": len(self.holdings),
            "is_active": bool(self.holdings),
            "nav": nav,
        }
        if usage > 1.000000001:
            raise ValueError("capital usage exceeds one")
        self.rows.append(row)
        self.cash_rows.append(
            {
                "trade_date": trade_date,
                "cash": float(self.cash or 0.0),
                "cash_before_execution": float(self.previous_cash or 0.0),
                "cash_change": float(self.cash or 0.0) - float(self.previous_cash or 0.0),
                "fees": fees,
                "dividends": 0.0,
                "other_cash_flow": 0.0,
                "nav": nav,
                "cash_weight": row["cash_weight"],
                "capital_invested": invested,
                "cash_reconciled": float(self.cash or 0.0) + invested - nav,
            }
        )
        self.previous_nav = nav
        self.previous_cash = float(self.cash or 0.0)
        return row

    def daily_pnl(self) -> pd.DataFrame:
        return pd.DataFrame(self.rows)

    def holdings_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.holding_rows)

    def cash_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.cash_rows)


def assert_accounting_invariants(daily: pd.DataFrame, tolerance: float = 1e-10) -> None:
    if daily.empty:
        return
    if (daily["capital_usage"] > 1.0 + tolerance).any():
        raise ValueError("capital usage invariant violated")
    if (daily["fill_ratio"] < -tolerance).any() or (daily["fill_ratio"] > 1.0 + tolerance).any():
        raise ValueError("fill ratio invariant violated")
    if daily["nav"].le(0).any():
        raise ValueError("NAV must remain positive")
    if {"nav_open", "nav_close", "nav"}.issubset(daily.columns):
        if (daily["nav_close"] - daily["nav"]).abs().gt(tolerance).any():
            raise ValueError("nav_close does not reconcile to nav")
    if "capital_invested" in daily and "cash_weight" in daily:
        exposure_sum = daily["capital_invested"] / daily["nav"] + daily["cash_weight"]
        if (exposure_sum.sub(1.0).abs() > tolerance).any():
            raise ValueError("cash and invested capital do not reconcile to NAV")
    if {"gross_return", "net_return"}.issubset(daily.columns):
        cost_columns = [
            "commission_return",
            "exchange_fee_return",
            "tax_return",
            "slippage_return",
            "impact_return",
            "premium_discount_return",
        ]
        if all(column in daily for column in cost_columns):
            costs = daily[cost_columns].sum(axis=1)
            if (daily["net_return"] - (daily["gross_return"] + costs)).abs().gt(tolerance).any():
                raise ValueError("gross/net return cost decomposition does not reconcile")
