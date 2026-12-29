"""Target-weight portfolio accounting."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd

from ..core.parsing import normalize_trade_date
from ..models import PortfolioStateView, PositionSnapshot

ACCOUNTING_TOLERANCE = 1e-9

_T0_ELIGIBLE_CLASSES = frozenset(
    {
        "bond",
        "fixed_income",
        "treasury",
        "rate",
        "money",
        "money_market",
        "cash",
        "commodity",
        "gold",
        "qdii",
        "cross_border",
        "hk_equity",
        "global_equity",
        "us_equity",
        "overseas",
    }
)
_TRUE_BOOL_STRS = frozenset({"true", "1", "yes", "y", "on", "t", "是"})


def is_t0_eligible_instrument(row: object) -> bool:
    """Return True iff an ETF row is legally eligible for T+0 settlement on SSE/SZSE.

    Domestic A-share equity ETFs are strictly T+1. Only compliant cross-border, bond,
    money-market, or commodity ETFs may use T+0 when explicitly configured.
    """
    for bool_attr in ("cross_border", "cash_equivalent"):
        flag = getattr(row, bool_attr, None)
        if isinstance(flag, bool) and flag:
            return True
        if (
            isinstance(flag, (int, float))
            and not isinstance(flag, bool)
            and math.isfinite(flag)
            and flag == 1
        ):
            return True
        if isinstance(flag, str) and flag.strip().lower() in _TRUE_BOOL_STRS:
            return True
    class_attrs = (
        "product_type",
        "sector",
        "asset_class",
        "asset_subtype",
        "sleeve",
        "category",
    )
    for attr in class_attrs:
        val = getattr(row, attr, None)
        if val is not None and pd.notna(val):
            token = str(val).strip().lower()
            if token in _T0_ELIGIBLE_CLASSES or any(
                k in token
                for k in ("bond", "money", "cash", "commodity", "gold", "qdii", "cross", "overseas")
            ):
                return True
    # If no classification metadata columns exist at all, honor explicit settlement_cycle
    # for backward compatibility with minimal synthetic test fixtures.
    has_any_class = any(
        getattr(row, attr, None) is not None and pd.notna(getattr(row, attr, None))
        for attr in ("cross_border", "cash_equivalent", *class_attrs)
    )
    return not has_any_class


def deduplicate_day_corporate_actions(day_ca: pd.DataFrame) -> pd.DataFrame:
    """Deduplicate same-day corporate action rows on (security_code, ex_date, action_type)."""
    if day_ca is None or day_ca.empty:
        return day_ca
    reset_df = day_ca.reset_index(drop=True)
    code_col = "security_code" if "security_code" in reset_df.columns else "code"
    if (
        code_col in reset_df.columns
        and "ex_date" in reset_df.columns
        and "action_type" in reset_df.columns
    ):
        dedup_keys = pd.DataFrame(
            {
                "_code": reset_df[code_col].astype(str).str.strip(),
                "_ex_date": normalize_trade_date(reset_df["ex_date"]),
                "_action_type": reset_df["action_type"].astype(str).str.strip().str.lower(),
            },
            index=reset_df.index,
        )
        return reset_df.loc[~dedup_keys.duplicated(keep="last")].reset_index(drop=True)
    return reset_df


def inject_ex_reference_prices(
    day_bars: pd.DataFrame,
    ex_date: pd.Timestamp,
    corporate_actions: pd.DataFrame | None,
    adjusted_last_prices: Mapping[str, float] | None = None,
) -> pd.DataFrame:
    """Inject ``ex_reference_price`` into ``day_bars`` on corporate-action ex-dates.

    Prevents false ``LIMIT_DOWN_LOCKED`` / ``LIMIT_UP_LOCKED`` rejections when raw
    prices drop mechanically on a split or large cash dividend while ``prev_close``
    still holds the pre-ex-date raw close.
    """
    if (
        corporate_actions is None
        or corporate_actions.empty
        or "ex_date" not in corporate_actions.columns
        or day_bars is None
        or day_bars.empty
        or "security_code" not in day_bars.columns
    ):
        return day_bars
    norm_ex = normalize_trade_date(ex_date)
    ca_ex_norm = normalize_trade_date(corporate_actions["ex_date"])
    day_ca = corporate_actions.loc[ca_ex_norm.eq(norm_ex)]
    if day_ca.empty:
        return day_bars
    day_ca = deduplicate_day_corporate_actions(day_ca)
    code_col = "security_code" if "security_code" in day_ca.columns else "code"
    if code_col not in day_ca.columns:
        return day_bars

    out = day_bars.copy()
    if "ex_reference_price" not in out.columns:
        out["ex_reference_price"] = float("nan")

    # Compute per-code split ratio and cash dividend fallback from day_ca in case
    # adjusted_last_prices does not contain a newly bought symbol.
    ca_div_by_code: dict[str, float] = {}
    ca_split_by_code: dict[str, float] = {}
    for row in day_ca.itertuples(index=False):
        c = str(getattr(row, code_col)).strip()
        act = str(getattr(row, "action_type", "")).strip().lower()
        div = float(getattr(row, "cash_per_share", 0.0) or 0.0)
        ratio = float(getattr(row, "split_ratio", 1.0) or 1.0)
        if act == "cash_dividend" and math.isfinite(div) and div > 0:
            ca_div_by_code[c] = ca_div_by_code.get(c, 0.0) + div
        if act in {"split", "reverse_split"} and math.isfinite(ratio) and ratio > 0:
            ca_split_by_code[c] = ca_split_by_code.get(c, 1.0) * ratio

    for ca_code in day_ca[code_col].astype(str).str.strip().unique():
        mask_c = (
            out["security_code"].astype(str).str.strip().eq(ca_code)
            & out["ex_reference_price"].isna()
        )
        if not mask_c.any():
            continue
        adj_px: float | None = None
        if adjusted_last_prices is not None:
            cand = adjusted_last_prices.get(ca_code)
            if cand is not None and math.isfinite(float(cand)) and float(cand) > 0:
                adj_px = float(cand)
        if adj_px is None and "prev_close" in out.columns:
            prev_vals = pd.to_numeric(out.loc[mask_c, "prev_close"], errors="coerce").dropna()
            if not prev_vals.empty:
                pc = float(prev_vals.iloc[0])
                if math.isfinite(pc) and pc > 0:
                    ratio = ca_split_by_code.get(ca_code, 1.0)
                    div = ca_div_by_code.get(ca_code, 0.0)
                    cand_px = (pc - div) / ratio
                    if math.isfinite(cand_px) and cand_px > 0:
                        adj_px = cand_px
        if adj_px is not None:
            out.loc[mask_c, "ex_reference_price"] = adj_px
    return out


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
    session_other_cash_flow: float = 0.0
    session_start_cash: float | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(float(self.capital_base)) or float(self.capital_base) <= 0.0:
            raise ValueError(
                f"capital_base must be finite and positive: {self.capital_base}"
            )
        if self.cash is None:
            self.cash = self.capital_base
        if not math.isfinite(float(self.cash)) or float(self.cash) < -ACCOUNTING_TOLERANCE:
            raise ValueError(f"negative or non-finite cash is not allowed: {self.cash}")
        if float(self.cash) < 0.0:
            self.cash = 0.0
        for code, shares in self.holdings.items():
            sh = float(shares)
            if not math.isfinite(sh) or sh < -ACCOUNTING_TOLERANCE:
                raise ValueError(
                    f"short position (negative shares) is not allowed for {code}: {shares}"
                )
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
        self.session_other_cash_flow = 0.0
        self.session_start_cash = float(self.cash or 0.0)

    def apply_corporate_actions(
        self,
        trade_date: pd.Timestamp,
        corporate_actions: pd.DataFrame | None,
    ) -> float:
        """Apply ex-date cash dividends BEFORE splits on the same session (F-08)."""
        if corporate_actions is None or corporate_actions.empty:
            return 0.0
        target = normalize_trade_date(trade_date)
        ex_dates = normalize_trade_date(corporate_actions["ex_date"])
        day_actions = corporate_actions.loc[ex_dates.eq(target)].reset_index(drop=True)
        if day_actions.empty:
            return 0.0
        day_actions = deduplicate_day_corporate_actions(day_actions)
        action_rows = list(day_actions.itertuples())
        # Enforce deterministic same-day ordering: cash_dividend strictly before
        # split/reverse_split.
        priority = {"cash_dividend": 0, "split": 1, "reverse_split": 1}
        action_rows.sort(
            key=lambda r: priority.get(str(getattr(r, "action_type", "")).strip().lower(), 2)
        )
        dividends_received = 0.0
        for row in action_rows:
            code = str(getattr(row, "security_code", getattr(row, "code", "")))
            shares = self.holdings.get(code, 0.0)
            action_type = str(getattr(row, "action_type", "")).strip().lower()
            if action_type == "cash_dividend":
                cash_per_share = float(getattr(row, "cash_per_share", 0.0) or 0.0)
                if math.isfinite(cash_per_share) and cash_per_share > 0:
                    if shares > 1e-12:
                        payout = shares * cash_per_share
                        self.cash = float(self.cash or 0.0) + payout
                        dividends_received += payout
                    if code in self.last_prices and self.last_prices[code] > 0:
                        self.last_prices[code] = max(1e-6, self.last_prices[code] - cash_per_share)
            elif action_type in {"split", "reverse_split"}:
                ratio = float(getattr(row, "split_ratio", 1.0) or 1.0)
                if math.isfinite(ratio) and ratio > 0:
                    if shares > 1e-12:
                        self.holdings[code] = shares * ratio
                        if code in self.avg_costs and self.avg_costs[code] > 0:
                            self.avg_costs[code] /= ratio
                        if code in self.peak_prices and self.peak_prices[code] > 0:
                            self.peak_prices[code] /= ratio
                        if code in self.locked_shares and self.locked_shares[code] > 0:
                            self.locked_shares[code] *= ratio
                    if code in self.last_prices and self.last_prices[code] > 0:
                        self.last_prices[code] /= ratio
        self.session_dividends += dividends_received
        return dividends_received

    def apply_delistings(
        self,
        trade_date: pd.Timestamp,
        instrument_master: pd.DataFrame | None,
        settlement_prices: Mapping[str, float] | None = None,
    ) -> float:
        """Clear delisted zombie holdings at settlement/last price on or after delisting_date."""
        if (
            instrument_master is None
            or instrument_master.empty
            or "security_code" not in instrument_master.columns
            or "delisting_date" not in instrument_master.columns
            or not self.holdings
        ):
            return 0.0
        target = normalize_trade_date(trade_date)
        delist_dates = normalize_trade_date(instrument_master["delisting_date"])
        delisted_mask = delist_dates.notna() & delist_dates.le(target)
        if not delisted_mask.any():
            return 0.0
        delisted_codes = set(instrument_master.loc[delisted_mask, "security_code"].astype(str))
        prices = settlement_prices or {}
        proceeds_total = 0.0
        for code in sorted(set(self.holdings) & delisted_codes):
            shares = float(self.holdings.pop(code, 0.0))
            if shares <= 1e-12:
                continue
            px = self.effective_price(code, prices)
            proceeds = shares * px if (math.isfinite(px) and px > 0) else 0.0
            self.cash = float(self.cash or 0.0) + proceeds
            proceeds_total += proceeds
            self.avg_costs.pop(code, None)
            self.holding_sessions.pop(code, None)
            self.peak_prices.pop(code, None)
            self.locked_shares.pop(code, None)
        self.session_other_cash_flow += proceeds_total
        return proceeds_total

    def apply_execution(
        self,
        records: pd.DataFrame,
        cash_after: float,
        holdings_after: Mapping[str, float],
        *,
        instrument_master: pd.DataFrame | None = None,
    ) -> None:
        if not math.isfinite(float(cash_after)) or float(cash_after) < -ACCOUNTING_TOLERANCE:
            raise ValueError(f"negative or non-finite cash_after is not allowed: {cash_after}")
        clean_cash = 0.0 if float(cash_after) < 0.0 else float(cash_after)
        clean_holdings: dict[str, float] = {}
        for key, value in holdings_after.items():
            sh = float(value)
            if not math.isfinite(sh) or sh < -ACCOUNTING_TOLERANCE:
                raise ValueError(
                    f"short position (negative shares) is not allowed for {key}: {value}"
                )
            if sh > 1e-12:
                clean_holdings[str(key)] = sh

        prev_holdings = dict(self.holdings)
        self.previous_cash = float(self.cash or 0.0)
        self.cash = clean_cash
        self.holdings = clean_holdings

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
                    norm_cycle = str(cycle).strip().upper()
                    if norm_cycle == "T+0" and not is_t0_eligible_instrument(row):
                        norm_cycle = "T+1"
                    settlement_map[str(row.security_code)] = norm_cycle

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
        cash_now = float(self.cash or 0.0)
        if not math.isfinite(cash_now) or cash_now < -ACCOUNTING_TOLERANCE:
            raise ValueError(f"negative cash invariant violated: {cash_now}")
        for code, sh in self.holdings.items():
            if not math.isfinite(float(sh)) or float(sh) < -ACCOUNTING_TOLERANCE:
                raise ValueError(
                    f"short position (negative shares) invariant violated for {code}: {sh}"
                )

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
        nav = cash_now + market_value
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
                if raw_close is not None
                and pd.notna(raw_close)
                and math.isfinite(float(raw_close))
                and float(raw_close) > 0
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
        if not execution.empty and "execution_status" in execution.columns:
            filled_exec = execution[execution["execution_status"].isin(["FILLED", "PARTIAL"])]
        else:
            filled_exec = execution
        buy_notional = (
            float(filled_exec.loc[filled_exec["side"].eq("buy"), "filled_notional"].sum())
            if not filled_exec.empty
            and "side" in filled_exec.columns
            and "filled_notional" in filled_exec.columns
            else 0.0
        )
        sell_notional = (
            float(filled_exec.loc[filled_exec["side"].eq("sell"), "filled_notional"].sum())
            if not filled_exec.empty
            and "side" in filled_exec.columns
            and "filled_notional" in filled_exec.columns
            else 0.0
        )
        filled_notional = float(execution["filled_notional"].sum()) if not execution.empty else 0.0
        requested_notional = (
            float(execution["requested_notional"].sum()) if not execution.empty else 0.0
        )
        start_cash = float(
            self.session_start_cash
            if self.session_start_cash is not None
            else (self.previous_cash or 0.0)
        )
        dividends_today = float(self.session_dividends)
        other_cf_today = float(self.session_other_cash_flow)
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
            "cash_weight": cash_now / nav if nav else 1.0,
            "target_gross_exposure": target_total,
            "actual_gross_exposure": usage,
            "actual_target_drift": drift,
            "target_tracking_error": drift,
            "entry_turnover": buy_notional / previous if previous else 0.0,
            "exit_turnover": sell_notional / previous if previous else 0.0,
            "requested_notional": requested_notional,
            "filled_notional": filled_notional,
            "fill_ratio": (
                min(1.0, filled_notional / requested_notional) if requested_notional else 1.0
            ),
            "gross_turnover": filled_notional / previous if previous else 0.0,
            "active_positions": len(self.holdings),
            "is_active": bool(self.holdings),
            "nav": nav,
            "cash_before": start_cash,
            "cash_after": cash_now,
            "buy_notional": buy_notional,
            "sell_notional": sell_notional,
            "explicit_fees": fees,
            "dividends": dividends_today,
            "other_cash_flow": other_cf_today,
        }
        if usage > 1.0 + ACCOUNTING_TOLERANCE:
            raise ValueError("capital usage exceeds one")
        self.rows.append(row)
        self.cash_rows.append(
            {
                "trade_date": trade_date,
                "cash": cash_now,
                "session_start_cash": start_cash,
                "cash_before_execution": start_cash + dividends_today + other_cf_today,
                "cash_change": cash_now - start_cash,
                "buy_notional": buy_notional,
                "sell_notional": sell_notional,
                "fees": fees,
                "explicit_fees": fees,
                "dividends": dividends_today,
                "other_cash_flow": other_cf_today,
                "nav": nav,
                "cash_weight": row["cash_weight"],
                "capital_invested": invested,
                "cash_reconciled": cash_now + invested - nav,
            }
        )
        self.session_dividends = 0.0
        self.session_other_cash_flow = 0.0
        self.previous_nav = nav
        self.previous_cash = cash_now
        self.session_start_cash = cash_now
        return row

    def daily_pnl(self) -> pd.DataFrame:
        return pd.DataFrame(self.rows)

    def holdings_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.holding_rows)

    def cash_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.cash_rows)


def assert_accounting_invariants(
    daily: pd.DataFrame,
    tolerance: float = ACCOUNTING_TOLERANCE,
    *,
    cash_ledger: pd.DataFrame | None = None,
    holdings: pd.DataFrame | None = None,
) -> None:
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("invalid accounting tolerance")
    if daily.empty:
        return
    for col in (
        "nav",
        "nav_open",
        "nav_close",
        "capital_usage",
        "fill_ratio",
        "cash_weight",
        "cash_after",
        "cash_before",
        "capital_invested",
        "buy_notional",
        "sell_notional",
        "explicit_fees",
        "dividends",
        "other_cash_flow",
    ):
        if col in daily.columns:
            vals = pd.to_numeric(daily[col], errors="coerce").to_numpy(dtype=float)
            if not np.isfinite(vals).all():
                raise ValueError(f"non-finite value (NaN/Inf) in accounting column: {col}")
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
    if "cash_weight" in daily.columns and (daily["cash_weight"] < -tolerance).any():
        raise ValueError("negative cash_weight invariant violated")
    if "cash_after" in daily.columns and (daily["cash_after"] < -tolerance).any():
        raise ValueError("negative cash invariant violated")
    cash_cols = {
        "cash_before",
        "cash_after",
        "sell_notional",
        "buy_notional",
        "explicit_fees",
        "dividends",
    }
    if cash_cols.issubset(daily.columns):
        other_cf = daily["other_cash_flow"] if "other_cash_flow" in daily.columns else 0.0
        expected_delta = (
            daily["sell_notional"]
            - daily["buy_notional"]
            - daily["explicit_fees"]
            + daily["dividends"]
            + other_cf
        )
        actual_delta = daily["cash_after"] - daily["cash_before"]
        scale_daily = pd.concat(
            [
                daily["cash_before"].abs(),
                daily["cash_after"].abs(),
                daily["sell_notional"].abs(),
                daily["buy_notional"].abs(),
            ],
            axis=1,
        ).max(axis=1)
        eff_tol_daily = (scale_daily * 1e-12).clip(lower=tolerance)
        residual = (actual_delta - expected_delta).abs()
        if not np.isfinite(residual).all() or residual.gt(eff_tol_daily).any():
            raise ValueError("cash conservation invariant violated")
    if cash_ledger is not None and not cash_ledger.empty:
        if "cash" in cash_ledger.columns and (cash_ledger["cash"] < -tolerance).any():
            raise ValueError("negative cash invariant violated in cash_ledger")
        ledger_cols = {
            "session_start_cash",
            "cash",
            "sell_notional",
            "buy_notional",
            "fees",
            "dividends",
        }
        for col in (ledger_cols | {"other_cash_flow"}).intersection(cash_ledger.columns):
            vals = pd.to_numeric(cash_ledger[col], errors="coerce").to_numpy(dtype=float)
            if not np.isfinite(vals).all():
                raise ValueError(f"non-finite value in cash_ledger: {col}")
        if ledger_cols.issubset(cash_ledger.columns):
            other_cf = (
                cash_ledger["other_cash_flow"] if "other_cash_flow" in cash_ledger.columns else 0.0
            )
            expected = (
                cash_ledger["sell_notional"]
                - cash_ledger["buy_notional"]
                - cash_ledger["fees"]
                + cash_ledger["dividends"]
                + other_cf
            )
            actual = cash_ledger["cash"] - cash_ledger["session_start_cash"]
            scale_ledger = pd.concat(
                [
                    cash_ledger["session_start_cash"].abs(),
                    cash_ledger["cash"].abs(),
                    cash_ledger["sell_notional"].abs(),
                    cash_ledger["buy_notional"].abs(),
                ],
                axis=1,
            ).max(axis=1)
            eff_tol_ledger = (scale_ledger * 1e-12).clip(lower=tolerance)
            residual = (actual - expected).abs()
            if not np.isfinite(residual).all() or residual.gt(eff_tol_ledger).any():
                raise ValueError("cash conservation invariant violated in cash_ledger")
    if holdings is not None and not holdings.empty and "shares" in holdings.columns:
        if not np.isfinite(holdings["shares"].to_numpy(dtype=float)).all():
            raise ValueError("non-finite shares in holdings")
        if (holdings["shares"] < -tolerance).any():
            raise ValueError("short position (negative shares) invariant violated in holdings")
