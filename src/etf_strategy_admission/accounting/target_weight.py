"""Target-weight portfolio accounting."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

import pandas as pd

from ..models import PortfolioStateView, PositionSnapshot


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
    avg_costs: dict[str, float] = field(default_factory=dict)
    holding_sessions: dict[str, int] = field(default_factory=dict)
    peak_prices: dict[str, float] = field(default_factory=dict)
    locked_shares: dict[str, float] = field(default_factory=dict)
    peak_nav: float | None = None
    session_dividends: float = 0.0
    session_start_cash: float | None = None

    def __post_init__(self) -> None:
        if self.cash is None:
            self.cash = self.capital_base
        if self.previous_nav is None:
            self.previous_nav = self.capital_base
        if self.previous_cash is None:
            self.previous_cash = float(self.cash)
        if self.session_start_cash is None:
            self.session_start_cash = float(self.previous_cash)
        if self.peak_nav is None:
            self.peak_nav = float(self.previous_nav)

    def on_session_start(self) -> None:
        """Clear intraday T+1 share locks and dividend accumulators on new session."""
        self.locked_shares.clear()
        self.session_dividends = 0.0
        self.session_start_cash = float(self.cash or 0.0)

    def apply_corporate_actions(
        self,
        trade_date: pd.Timestamp,
        corporate_actions: pd.DataFrame | None,
    ) -> float:
        """Apply ex-date cash dividends and splits before session execution (F-08)."""
        if corporate_actions is None or corporate_actions.empty:
            return 0.0
        target = pd.Timestamp(trade_date).normalize()
        ex_dates = pd.to_datetime(corporate_actions["ex_date"]).dt.normalize()
        day_actions = corporate_actions.loc[ex_dates.eq(target)]
        if day_actions.empty:
            return 0.0
        dividends_received = 0.0
        for row in day_actions.itertuples():
            code = str(getattr(row, "security_code", getattr(row, "code", "")))
            shares = self.holdings.get(code, 0.0)
            if shares <= 1e-12:
                continue
            action_type = str(getattr(row, "action_type", "")).strip().lower()
            if action_type == "cash_dividend":
                cash_per_share = float(getattr(row, "cash_per_share", 0.0) or 0.0)
                if math.isfinite(cash_per_share) and cash_per_share > 0:
                    payout = shares * cash_per_share
                    self.cash = float(self.cash or 0.0) + payout
                    dividends_received += payout
            elif action_type in {"split", "reverse_split"}:
                ratio = float(getattr(row, "split_ratio", 1.0) or 1.0)
                if math.isfinite(ratio) and ratio > 0:
                    self.holdings[code] = shares * ratio
                    if code in self.avg_costs and self.avg_costs[code] > 0:
                        self.avg_costs[code] /= ratio
                    if code in self.peak_prices and self.peak_prices[code] > 0:
                        self.peak_prices[code] /= ratio
                    if code in self.last_prices and self.last_prices[code] > 0:
                        self.last_prices[code] /= ratio
                    if code in self.locked_shares and self.locked_shares[code] > 0:
                        self.locked_shares[code] *= ratio
        self.session_dividends += dividends_received
        return dividends_received

    def apply_execution(
        self,
        records: pd.DataFrame,
        cash_after: float,
        holdings_after: Mapping[str, float],
        *,
        instrument_master: pd.DataFrame | None = None,
    ) -> None:
        prev_holdings = dict(self.holdings)
        self.previous_cash = float(self.cash or 0.0)
        self.cash = float(cash_after)
        self.holdings = {
            str(key): float(value) for key, value in holdings_after.items() if float(value) > 1e-12
        }

        settlement_map: dict[str, str] = {}
        if (
            instrument_master is not None
            and not instrument_master.empty
            and "security_code" in instrument_master.columns
            and "settlement_cycle" in instrument_master.columns
        ):
            for row in instrument_master.itertuples():
                cycle = getattr(row, "settlement_cycle", None)
                if pd.notna(cycle) and str(cycle).strip():
                    settlement_map[str(row.security_code)] = str(cycle).strip().upper()

        if records is not None and not records.empty:
            for row in records.itertuples():
                status = str(getattr(row, "execution_status", "")).upper()
                if status not in {"FILLED", "PARTIAL"}:
                    continue
                code = str(row.security_code)
                side = str(row.side).lower()
                filled_shares = float(getattr(row, "filled_shares", 0.0) or 0.0)
                exec_price = float(getattr(row, "execution_price", 0.0) or 0.0)
                if side == "buy" and filled_shares > 0:
                    prev_sh = prev_holdings.get(code, 0.0)
                    prev_cost = self.avg_costs.get(code, exec_price)
                    new_sh = prev_sh + filled_shares
                    if new_sh > 0 and math.isfinite(exec_price) and exec_price > 0:
                        self.avg_costs[code] = (
                            prev_sh * prev_cost + filled_shares * exec_price
                        ) / new_sh
                        self.peak_prices[code] = max(
                            self.peak_prices.get(code, exec_price), exec_price
                        )
                    self.holding_sessions.setdefault(code, 0)
                    cycle = settlement_map.get(code, "T+1")
                    if cycle != "T+0":
                        self.locked_shares[code] = self.locked_shares.get(code, 0.0) + filled_shares

        tracked_codes = (
            set(self.avg_costs)
            | set(self.holding_sessions)
            | set(self.peak_prices)
            | set(self.locked_shares)
        )
        for code in tracked_codes:
            if code not in self.holdings:
                self.avg_costs.pop(code, None)
                self.holding_sessions.pop(code, None)
                self.peak_prices.pop(code, None)
                self.locked_shares.pop(code, None)

    def effective_price(self, code: str, prices: Mapping[str, float]) -> float:
        raw = prices.get(code)
        if raw is not None and pd.notna(raw):
            price = float(raw)
            if math.isfinite(price) and price > 0:
                return price
        return float(self.last_prices.get(code, 0.0))

    def state_view(
        self,
        as_of_date: date | pd.Timestamp,
        close_prices: Mapping[str, float] | None = None,
    ) -> PortfolioStateView:
        """Build an immutable point-in-time PortfolioStateView as of T close (F-04)."""
        prices = close_prices or {}
        as_of = as_of_date.date() if isinstance(as_of_date, pd.Timestamp) else as_of_date
        market_values: dict[str, float] = {}
        eff_prices: dict[str, float] = {}
        for code, shares in self.holdings.items():
            price = self.effective_price(code, prices)
            eff_prices[code] = price
            market_values[code] = shares * price
        nav = float(self.cash or 0.0) + sum(market_values.values())
        peak = max(float(self.peak_nav or nav), nav)
        drawdown = (nav / peak - 1.0) if peak > 0 else 0.0
        positions: dict[str, PositionSnapshot] = {}
        for code, shares in self.holdings.items():
            price = eff_prices[code]
            mv = market_values[code]
            avg_cost = float(self.avg_costs.get(code, price))
            peak_px = max(float(self.peak_prices.get(code, price)), price)
            unrealized = (price / avg_cost - 1.0) if avg_cost > 0 and price > 0 else 0.0
            positions[code] = PositionSnapshot(
                code=code,
                shares=float(shares),
                avg_cost=avg_cost,
                market_value=mv,
                weight=mv / nav if nav > 0 else 0.0,
                holding_sessions=int(self.holding_sessions.get(code, 0)),
                peak_price_since_entry=peak_px,
                unrealized_return=unrealized,
                locked_shares=float(self.locked_shares.get(code, 0.0)),
            )
        return PortfolioStateView(
            as_of_date=as_of,
            nav=nav,
            cash=float(self.cash or 0.0),
            peak_nav=peak,
            current_drawdown=min(0.0, drawdown),
            positions=positions,
        )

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
        for code in self.holdings:
            self.holding_sessions[code] = self.holding_sessions.get(code, 0) + 1
            px = self.effective_price(code, close_prices)
            if px > 0:
                self.peak_prices[code] = max(self.peak_prices.get(code, px), px)
        market_value = sum(
            shares * self.effective_price(code, close_prices)
            for code, shares in self.holdings.items()
        )
        nav = float(self.cash or 0.0) + market_value
        self.peak_nav = max(float(self.peak_nav or nav), nav)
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
        start_cash = float(
            self.session_start_cash
            if self.session_start_cash is not None
            else (self.previous_cash or 0.0)
        )
        self.cash_rows.append(
            {
                "trade_date": trade_date,
                "cash": float(self.cash or 0.0),
                "session_start_cash": start_cash,
                "cash_before_execution": start_cash + float(self.session_dividends),
                "cash_change": float(self.cash or 0.0) - start_cash,
                "fees": fees,
                "dividends": float(self.session_dividends),
                "other_cash_flow": 0.0,
                "nav": nav,
                "cash_weight": row["cash_weight"],
                "capital_invested": invested,
                "cash_reconciled": float(self.cash or 0.0) + invested - nav,
            }
        )
        self.session_dividends = 0.0
        self.previous_nav = nav
        self.previous_cash = float(self.cash or 0.0)
        self.session_start_cash = float(self.cash or 0.0)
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
        if (exposure_sum - 1.0).abs().gt(tolerance).any():
            raise ValueError("invested weight plus cash weight does not equal one")
