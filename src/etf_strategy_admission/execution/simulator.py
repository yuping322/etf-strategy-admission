"""Deterministic ETF target-weight execution simulator."""

from __future__ import annotations

import math
from collections.abc import Mapping

import pandas as pd

from ..models import ExecutionScenario, OrderIntent
from .contracts import ExecutionResult


def execute_rebalance(
    *,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    intent_id: str,
    trade_date: pd.Timestamp,
    current_prices: Mapping[str, float],
    execution_bars: pd.DataFrame,
    target_weights: Mapping[str, float],
    current_holdings: Mapping[str, float],
    cash: float,
    scenario: ExecutionScenario,
    nav: float,
    instrument_master: pd.DataFrame,
    locked_shares: Mapping[str, float] | None = None,
    order_intents: Mapping[str, OrderIntent] | None = None,
) -> ExecutionResult:
    """Execute a single target snapshot.

    Sells are processed before buys. The simulator does not silently
    renormalize rejected buys unless the scenario explicitly permits it.
    """
    holdings = {
        str(key): float(value) for key, value in current_holdings.items() if float(value) > 0
    }
    current_prices = {
        str(key): float(value)
        for key, value in current_prices.items()
        if pd.notna(value) and float(value) > 0
    }
    bars = execution_bars.set_index("security_code") if not execution_bars.empty else pd.DataFrame()
    target_value = {
        code: float(weight) * nav for code, weight in target_weights.items() if float(weight) > 0
    }
    total_target_weight = sum(float(weight) for weight in target_weights.values())
    max_invested_weight = 1.0 - scenario.cash_buffer
    if total_target_weight > max_invested_weight + 1e-12:
        if not scenario.allow_renormalize_after_reject or total_target_weight <= 0:
            return _rejected_target(
                run_id=run_id,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                intent_id=intent_id,
                trade_date=trade_date,
                scenario=scenario,
                reason="CASH_BUFFER_EXCEEDED",
                cash=cash,
                holdings=holdings,
            )
        scale = max_invested_weight / total_target_weight
        target_value = {code: value * scale for code, value in target_value.items()}
    current_value = {
        code: shares * current_prices.get(code, 0.0) for code, shares in holdings.items()
    }
    all_codes = sorted(set(holdings) | set(target_value))
    requests: list[dict[str, object]] = []
    order_seq = 0

    # Sells first so their proceeds can fund buys.
    deltas: dict[str, float] = {}
    for code in all_codes:
        deltas[code] = target_value.get(code, 0.0) - current_value.get(code, 0.0)
    for code in all_codes:
        if deltas[code] >= 0:
            continue
        if nav > 0 and abs(deltas[code]) / nav < scenario.drift_threshold:
            order_seq += 1
            requests.append(
                _no_trade(
                    code=code,
                    delta=deltas[code],
                    side="sell",
                    order_seq=order_seq,
                    run_id=run_id,
                    strategy_id=strategy_id,
                    strategy_version=strategy_version,
                    intent_id=intent_id,
                    trade_date=trade_date,
                    scenario=scenario,
                    holdings=holdings,
                    target_weight=target_weights.get(code, 0.0),
                    previous_weight=current_value.get(code, 0.0) / nav if nav else 0.0,
                    nav=nav,
                    reason="DRIFT_BELOW_THRESHOLD",
                )
            )
            continue
        order_seq += 1
        requests.append(
            _execute_one(
                code=code,
                delta=deltas[code],
                side="sell",
                order_seq=order_seq,
                run_id=run_id,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                intent_id=intent_id,
                trade_date=trade_date,
                bars=bars,
                scenario=scenario,
                holdings=holdings,
                cash_ref=[cash],
                instrument_master=instrument_master,
                target_weight=target_weights.get(code, 0.0),
                previous_weight=current_value.get(code, 0.0) / nav if nav else 0.0,
                nav=nav,
                locked_shares=locked_shares,
                order_intent=order_intents.get(code) if order_intents else None,
            )
        )
        cash = requests[-1].pop("_cash_after")  # type: ignore[assignment]

    for code in all_codes:
        if deltas[code] <= 0:
            continue
        if nav > 0 and abs(deltas[code]) / nav < scenario.drift_threshold:
            order_seq += 1
            requests.append(
                _no_trade(
                    code=code,
                    delta=deltas[code],
                    side="buy",
                    order_seq=order_seq,
                    run_id=run_id,
                    strategy_id=strategy_id,
                    strategy_version=strategy_version,
                    intent_id=intent_id,
                    trade_date=trade_date,
                    scenario=scenario,
                    holdings=holdings,
                    target_weight=target_weights.get(code, 0.0),
                    previous_weight=current_value.get(code, 0.0) / nav if nav else 0.0,
                    nav=nav,
                    reason="DRIFT_BELOW_THRESHOLD",
                )
            )
            continue
        order_seq += 1
        requests.append(
            _execute_one(
                code=code,
                delta=deltas[code],
                side="buy",
                order_seq=order_seq,
                run_id=run_id,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                intent_id=intent_id,
                trade_date=trade_date,
                bars=bars,
                scenario=scenario,
                holdings=holdings,
                cash_ref=[cash],
                instrument_master=instrument_master,
                target_weight=target_weights.get(code, 0.0),
                previous_weight=current_value.get(code, 0.0) / nav if nav else 0.0,
                nav=nav,
                locked_shares=locked_shares,
                order_intent=order_intents.get(code) if order_intents else None,
            )
        )
        cash = requests[-1].pop("_cash_after")  # type: ignore[assignment]

    records = pd.DataFrame(requests)
    if records.empty:
        records = pd.DataFrame(
            columns=[
                "run_id",
                "schema_version",
                "scenario_id",
                "scenario_role",
                "strategy_id",
                "strategy_version",
                "intent_id",
                "order_id",
                "trade_date",
                "security_code",
                "asset_subtype",
                "side",
                "previous_shares",
                "previous_weight",
                "target_weight",
                "requested_weight_delta",
                "reference_price",
                "requested_notional",
                "requested_shares",
                "capacity_notional",
                "capacity_shares",
                "filled_notional",
                "filled_shares",
                "fill_ratio",
                "execution_price",
                "commission",
                "exchange_fee",
                "tax",
                "slippage_cost",
                "impact_cost",
                "premium_discount_cost",
                "policy_id",
                "policy_version",
                "execution_status",
                "reject_reason",
            ]
        )
    fees = (
        float(
            records[
                [
                    "commission",
                    "exchange_fee",
                    "tax",
                    "slippage_cost",
                    "impact_cost",
                    "premium_discount_cost",
                ]
            ]
            .sum()
            .sum()
        )
        if not records.empty
        else 0.0
    )
    filled = float(records["filled_notional"].sum()) if not records.empty else 0.0
    return ExecutionResult(
        records=records,
        cash_after=float(cash),
        holdings_after=holdings,
        total_fees=fees,
        total_filled_notional=filled,
    )


def _execute_one(
    *,
    code: str,
    delta: float,
    side: str,
    order_seq: int,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    intent_id: str,
    trade_date: pd.Timestamp,
    bars: pd.DataFrame,
    scenario: ExecutionScenario,
    holdings: dict[str, float],
    cash_ref: list[float],
    instrument_master: pd.DataFrame,
    target_weight: float,
    previous_weight: float,
    nav: float,
    locked_shares: Mapping[str, float] | None = None,
    order_intent: OrderIntent | None = None,
) -> dict[str, object]:
    cash = float(cash_ref[0])
    requested_notional = abs(float(delta))
    base = {
        "run_id": run_id,
        "schema_version": "execution_record/1.0",
        "scenario_id": scenario.scenario_id,
        "scenario_role": scenario.scenario_role,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "intent_id": intent_id,
        "order_id": f"{intent_id}:{order_seq}",
        "trade_date": trade_date,
        "security_code": code,
        "asset_subtype": "etf",
        "side": side,
        "previous_shares": holdings.get(code, 0.0),
        "previous_weight": previous_weight,
        "target_weight": float(target_weight),
        "requested_weight_delta": float(delta / nav) if nav else 0.0,
        "reference_price": float("nan"),
        "requested_notional": requested_notional,
        "requested_shares": 0.0,
        "capacity_notional": 0.0,
        "capacity_shares": 0.0,
        "filled_notional": 0.0,
        "filled_shares": 0.0,
        "fill_ratio": 0.0,
        "execution_price": float("nan"),
        "commission": 0.0,
        "exchange_fee": 0.0,
        "tax": 0.0,
        "slippage_cost": 0.0,
        "impact_cost": 0.0,
        "premium_discount_cost": 0.0,
        "policy_id": scenario.policy_id,
        "policy_version": scenario.policy_version,
        "execution_status": "REJECTED",
        "reject_reason": "",
    }
    if "security_code" not in instrument_master or code not in set(
        instrument_master["security_code"].astype(str)
    ):
        return _finish(base, "INSTRUMENT_UNKNOWN", cash)
    instrument = instrument_master.loc[
        instrument_master["security_code"].astype(str).eq(code)
    ].iloc[0]
    listing_date = pd.Timestamp(instrument.get("listing_date"))
    if trade_date.normalize() < listing_date.normalize():
        return _finish(base, "NOT_LISTED", cash)
    delisting = instrument.get("delisting_date")
    if pd.notna(delisting) and trade_date.normalize() >= pd.Timestamp(delisting).normalize():
        return _finish(base, "DELISTED", cash)
    if code not in bars.index:
        return _finish(base, "PRICE_MISSING", cash)
    row = bars.loc[code]
    if _flag(row.get("suspended", False)):
        return _finish(base, "SUSPENDED", cash)
    if _flag(row.get("underlying_stale", False)) and not scenario.allow_stale_underlying:
        return _finish(base, "STALE_UNDERLYING_PRICE", cash)
    if _flag(row.get("limit_locked", False)):
        return _finish(base, "LIMIT_LOCKED", cash)
    if (
        scenario.execution_model == "intraday_trigger"
        and order_intent is not None
        and order_intent.trigger_type != "market"
        and order_intent.trigger_price is not None
    ):
        bar_open = float(row.get("open", row.get("close", float("nan"))))
        bar_high = float(row.get("high", bar_open))
        bar_low = float(row.get("low", bar_open))
        trig = float(order_intent.trigger_price)
        if order_intent.trigger_type == "stop_loss":
            if not (math.isfinite(bar_low) and bar_low <= trig):
                return _finish(base, "TRIGGER_NOT_HIT", cash, status="NO_TRADE_TRIGGER_NOT_HIT")
            price = min(bar_open, trig) if math.isfinite(bar_open) else trig
        else:
            if not (math.isfinite(bar_high) and bar_high >= trig):
                return _finish(base, "TRIGGER_NOT_HIT", cash, status="NO_TRADE_TRIGGER_NOT_HIT")
            price = max(bar_open, trig) if math.isfinite(bar_open) else trig
    else:
        price_field = "close" if scenario.execution_model == "next_close" else "open"
        price = float(row.get(price_field, row.get("close", float("nan"))))
    if not math.isfinite(price) or price <= 0:
        return _finish(base, "PRICE_MISSING", cash)
    if requested_notional < scenario.min_trade_notional:
        return _finish(base, "MIN_NOTIONAL", cash, status="NO_TRADE_MIN_NOTIONAL")
    volume_amount = float(row.get("amount", float("inf")))
    if not math.isfinite(volume_amount) or volume_amount <= 0:
        return _finish(base, "ADV_MISSING", cash)
    premium_discount_bps = float(row.get("premium_discount_bps", row.get("premium_discount", 0.0)))
    if (
        scenario.max_abs_premium_discount_bps is not None
        and math.isfinite(premium_discount_bps)
        and abs(premium_discount_bps) > scenario.max_abs_premium_discount_bps
    ):
        return _finish(
            base,
            "PREMIUM_TOO_HIGH" if premium_discount_bps > 0 else "DISCOUNT_TOO_HIGH",
            cash,
        )
    capacity = volume_amount * scenario.participation_rate
    base["capacity_notional"] = capacity
    base["capacity_shares"] = math.floor(capacity / price / scenario.lot_size) * scenario.lot_size
    base["reference_price"] = price
    fill_notional = min(requested_notional, capacity)
    if side == "buy":
        fill_notional = min(fill_notional, cash)
    shares = float(math.floor(fill_notional / price / scenario.lot_size) * scenario.lot_size)
    if shares <= 0 and side == "sell" and target_weight <= 1e-12:
        held_now = holdings.get(code, 0.0)
        locked_now = float(locked_shares.get(code, 0.0)) if locked_shares else 0.0
        sellable_now = max(0.0, held_now - locked_now)
        if sellable_now > 1e-12 and sellable_now * price <= capacity + 1e-12:
            shares = sellable_now
    if shares <= 0:
        return _finish(base, "LOT_TOO_SMALL", cash)
    fill_notional = shares * price
    price_adjustment = (scenario.slippage_bps + scenario.impact_bps) / 10_000
    if side == "buy":
        execution_price = price * (1 + price_adjustment)
    else:
        execution_price = price * (1 - price_adjustment)
    traded_notional = shares * execution_price
    commission = traded_notional * scenario.commission_rate
    exchange_fee = traded_notional * scenario.exchange_fee_rate
    tax = traded_notional * scenario.tax_rate if side == "sell" else 0.0
    premium = traded_notional * scenario.premium_discount_bps / 10_000
    total_cost = commission + exchange_fee + tax + premium
    if side == "buy" and traded_notional + commission + exchange_fee + premium > cash:
        if not scenario.auto_size_down_for_fees:
            return _finish(base, "INSUFFICIENT_CASH", cash)
        fee_mult = (
            1.0
            + scenario.commission_rate
            + scenario.exchange_fee_rate
            + scenario.premium_discount_bps / 10_000
        )
        max_lots = math.floor(cash / (scenario.lot_size * execution_price * fee_mult))
        while max_lots > 0:
            cand_shares = float(max_lots * scenario.lot_size)
            cand_traded = cand_shares * execution_price
            cand_comm = cand_traded * scenario.commission_rate
            cand_exch = cand_traded * scenario.exchange_fee_rate
            cand_prem = cand_traded * scenario.premium_discount_bps / 10_000
            if cand_traded + cand_comm + cand_exch + cand_prem <= cash:
                shares = cand_shares
                fill_notional = shares * price
                traded_notional = cand_traded
                commission = cand_comm
                exchange_fee = cand_exch
                premium = cand_prem
                total_cost = commission + exchange_fee + tax + premium
                break
            max_lots -= 1
        if max_lots <= 0:
            return _finish(base, "INSUFFICIENT_CASH", cash)
        if fill_notional < scenario.min_trade_notional:
            return _finish(base, "MIN_NOTIONAL", cash, status="NO_TRADE_MIN_NOTIONAL")
    if side == "buy":
        holdings[code] = holdings.get(code, 0.0) + shares
        cash -= traded_notional + total_cost
    else:
        held = holdings.get(code, 0.0)
        locked = float(locked_shares.get(code, 0.0)) if locked_shares else 0.0
        sellable = max(0.0, held - locked)
        if held > 0 and sellable <= 1e-12:
            return _finish(base, "T_PLUS_1_LOCKED", cash)
        actual = min(sellable, shares)
        if actual <= 0:
            return _finish(base, "NO_HOLDING", cash)
        shares = float(actual)
        traded_notional = shares * execution_price
        commission = traded_notional * scenario.commission_rate
        exchange_fee = traded_notional * scenario.exchange_fee_rate
        tax = traded_notional * scenario.tax_rate
        premium = traded_notional * scenario.premium_discount_bps / 10_000
        total_cost = commission + exchange_fee + tax + premium
        holdings[code] = holdings.get(code, 0.0) - shares
        if holdings[code] <= 1e-12:
            holdings.pop(code, None)
        cash += traded_notional - total_cost
    requested_shares = (
        math.floor(requested_notional / price / scenario.lot_size) * scenario.lot_size
    )
    base.update(
        {
            "requested_shares": requested_shares,
            "filled_notional": traded_notional,
            "filled_shares": shares,
            "fill_ratio": min(1.0, traded_notional / requested_notional),
            "execution_price": execution_price,
            "commission": commission,
            "exchange_fee": exchange_fee,
            "tax": tax,
            "slippage_cost": traded_notional * scenario.slippage_bps / 10_000,
            "impact_cost": traded_notional * scenario.impact_bps / 10_000,
            "premium_discount_cost": premium,
            "execution_status": "FILLED" if shares >= requested_shares else "PARTIAL",
        }
    )
    base["_cash_after"] = cash
    return base


def _finish(
    base: dict[str, object], reason: str, cash: float, *, status: str = "REJECTED"
) -> dict[str, object]:
    base["reject_reason"] = reason
    base["execution_status"] = status
    base["_cash_after"] = cash
    return base


def _flag(value: object) -> bool:
    return bool(value) if value is not None and not pd.isna(value) else False


def _no_trade(
    *,
    code: str,
    delta: float,
    side: str,
    order_seq: int,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    intent_id: str,
    trade_date: pd.Timestamp,
    scenario: ExecutionScenario,
    holdings: Mapping[str, float],
    target_weight: float,
    previous_weight: float,
    nav: float,
    reason: str,
) -> dict[str, object]:
    return {
        "run_id": run_id,
        "schema_version": "execution_record/1.0",
        "scenario_id": scenario.scenario_id,
        "scenario_role": scenario.scenario_role,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "intent_id": intent_id,
        "order_id": f"{intent_id}:{order_seq}",
        "trade_date": trade_date,
        "security_code": code,
        "asset_subtype": "etf",
        "side": side,
        "previous_shares": holdings.get(code, 0.0),
        "previous_weight": previous_weight,
        "target_weight": float(target_weight),
        "requested_weight_delta": float(delta / nav) if nav else 0.0,
        "reference_price": float("nan"),
        "requested_notional": abs(float(delta)),
        "requested_shares": 0.0,
        "capacity_notional": 0.0,
        "capacity_shares": 0.0,
        "filled_notional": 0.0,
        "filled_shares": 0.0,
        "fill_ratio": 0.0,
        "execution_price": float("nan"),
        "commission": 0.0,
        "exchange_fee": 0.0,
        "tax": 0.0,
        "slippage_cost": 0.0,
        "impact_cost": 0.0,
        "premium_discount_cost": 0.0,
        "policy_id": scenario.policy_id,
        "policy_version": scenario.policy_version,
        "execution_status": f"NO_TRADE_{reason}",
        "reject_reason": reason,
    }


def _rejected_target(
    *,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    intent_id: str,
    trade_date: pd.Timestamp,
    scenario: ExecutionScenario,
    reason: str,
    cash: float,
    holdings: dict[str, float],
) -> ExecutionResult:
    record = {
        "run_id": run_id,
        "schema_version": "execution_record/1.0",
        "scenario_id": scenario.scenario_id,
        "scenario_role": scenario.scenario_role,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "intent_id": intent_id,
        "order_id": f"{intent_id}:0",
        "trade_date": trade_date,
        "security_code": "",
        "asset_subtype": "etf",
        "side": "none",
        "previous_shares": 0.0,
        "previous_weight": 0.0,
        "target_weight": 0.0,
        "requested_weight_delta": 0.0,
        "reference_price": float("nan"),
        "requested_notional": 0.0,
        "requested_shares": 0.0,
        "capacity_notional": 0.0,
        "capacity_shares": 0.0,
        "filled_notional": 0.0,
        "filled_shares": 0.0,
        "fill_ratio": 0.0,
        "execution_price": float("nan"),
        "commission": 0.0,
        "exchange_fee": 0.0,
        "tax": 0.0,
        "slippage_cost": 0.0,
        "impact_cost": 0.0,
        "premium_discount_cost": 0.0,
        "policy_id": scenario.policy_id,
        "policy_version": scenario.policy_version,
        "execution_status": "REJECTED",
        "reject_reason": reason,
    }
    return ExecutionResult(
        records=pd.DataFrame([record]),
        cash_after=float(cash),
        holdings_after=holdings,
        total_fees=0.0,
        total_filled_notional=0.0,
    )
