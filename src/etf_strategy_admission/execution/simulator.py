"""Deterministic ETF target-weight execution simulator."""

from __future__ import annotations

import math
from collections.abc import Mapping

import pandas as pd

from ..core.parsing import normalize_trade_date
from ..models import ExecutionScenario, OrderIntent
from .contracts import ExecutionResult

RECORD_COLUMNS = [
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
    "explicit_fees",
    "implicit_slippage",
    "policy_id",
    "policy_version",
    "execution_status",
    "reject_reason",
]


def _validate_scenario(scenario: ExecutionScenario) -> None:
    """Validate ExecutionScenario rates and bounds before simulating orders."""
    rate_bounds = (
        ("commission_rate", scenario.commission_rate, 0.0, 1.0),
        ("exchange_fee_rate", scenario.exchange_fee_rate, 0.0, 1.0),
        ("tax_rate", scenario.tax_rate, 0.0, 1.0),
        ("participation_rate", scenario.participation_rate, 0.0, 1.0),
        ("drift_threshold", scenario.drift_threshold, 0.0, 1.0),
        ("cash_buffer", scenario.cash_buffer, 0.0, 1.0),
    )
    for name, val, lo, hi in rate_bounds:
        if not math.isfinite(val) or val < lo or val > hi:
            raise ValueError(f"ExecutionScenario.{name} out of bounds [{lo}, {hi}]: {val}")
    bps_bounds = (
        ("slippage_bps", scenario.slippage_bps, 0.0, 10_000.0),
        ("impact_bps", scenario.impact_bps, 0.0, 10_000.0),
        ("premium_discount_bps", scenario.premium_discount_bps, 0.0, 10_000.0),
    )
    for name, val, lo, hi in bps_bounds:
        if not math.isfinite(val) or val < lo or val > hi:
            raise ValueError(f"ExecutionScenario.{name} out of bounds [{lo}, {hi}]: {val}")
    if not math.isfinite(scenario.min_trade_notional) or scenario.min_trade_notional < 0.0:
        raise ValueError(
            "ExecutionScenario.min_trade_notional must be finite and >= 0: "
            f"{scenario.min_trade_notional}"
        )
    if not math.isfinite(scenario.min_commission) or scenario.min_commission < 0.0:
        raise ValueError(
            "ExecutionScenario.min_commission must be finite and >= 0: "
            f"{scenario.min_commission}"
        )
    if scenario.lot_size < 1:
        raise ValueError(f"ExecutionScenario.lot_size must be >= 1: {scenario.lot_size}")
    if scenario.max_abs_premium_discount_bps is not None and (
        not math.isfinite(scenario.max_abs_premium_discount_bps)
        or scenario.max_abs_premium_discount_bps < 0.0
    ):
        raise ValueError(
            "ExecutionScenario.max_abs_premium_discount_bps must be finite and >= 0: "
            f"{scenario.max_abs_premium_discount_bps}"
        )


def _resolve_price_limit_pct(code: str, instrument: pd.Series, row: pd.Series) -> float:
    """Resolve daily price limit percentage (±10% standard vs ±20% STAR/ChiNext)."""
    for container in (row, instrument):
        for col in ("price_limit_pct", "daily_limit_pct", "limit_pct"):
            val = container.get(col)
            if val is not None and pd.notna(val):
                pct = float(val)
                if math.isfinite(pct) and pct > 0:
                    return pct / 100.0 if pct > 1.0 else pct
    board = str(instrument.get("board", "") or "").strip().upper()
    if board in {"STAR", "CHINEXT", "GEM", "KC", "CYB", "STAR_CHINEXT"}:
        return 0.20
    prefix = code.split(".")[0]
    if prefix.startswith(("588", "589")):
        return 0.20
    return 0.10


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
    _validate_scenario(scenario)
    if not math.isfinite(float(cash)) or float(cash) < -1e-9:
        raise ValueError(f"execute_rebalance requires finite non-negative cash, got {cash}")
    if not math.isfinite(float(nav)) or float(nav) < 0.0:
        raise ValueError(f"execute_rebalance requires finite non-negative nav, got {nav}")
    holdings: dict[str, float] = {}
    for key, value in current_holdings.items():
        sh = float(value)
        if not math.isfinite(sh) or sh < -1e-9:
            raise ValueError(
                f"execute_rebalance requires finite non-negative holdings for {key}, got {value}"
            )
        if sh > 0:
            holdings[str(key)] = sh
    current_prices = {
        str(key): float(value)
        for key, value in current_prices.items()
        if pd.notna(value) and math.isfinite(float(value)) and float(value) > 0
    }
    bars = (
        execution_bars.drop_duplicates(subset=["security_code"], keep="last").set_index(
            "security_code"
        )
        if not execution_bars.empty
        else pd.DataFrame()
    )
    clean_targets: dict[str, float] = {}
    for code, weight in target_weights.items():
        w = float(weight)
        if not math.isfinite(w) or w < 0.0:
            raise ValueError(
                f"execute_rebalance requires finite non-negative target_weight "
                f"for {code}, got {weight}"
            )
        clean_targets[str(code)] = w
    target_value = {code: w * nav for code, w in clean_targets.items() if w > 0}
    total_target_weight = sum(clean_targets.values())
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
        is_full_exit = (
            float(target_weights.get(code, 0.0)) <= 1e-12 and holdings.get(code, 0.0) > 1e-12
        )
        if not is_full_exit and nav > 0 and abs(deltas[code]) / nav < scenario.drift_threshold:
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

    # Collect eligible buy orders and enforce cash_buffer + pro-rata cash allocation.
    eligible_buys: list[str] = []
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
        eligible_buys.append(code)

    reserved_cash = max(0.0, float(nav) * float(scenario.cash_buffer)) if nav > 0 else 0.0
    available_buy_cash = max(0.0, cash - reserved_cash)
    total_buy_requested = sum(deltas[c] for c in eligible_buys)
    buy_cost_mult = (1.0 + (scenario.slippage_bps + scenario.impact_bps) / 10_000.0) * (
        1.0
        + scenario.commission_rate
        + scenario.exchange_fee_rate
        + scenario.premium_discount_bps / 10_000.0
    )
    use_pro_rata = (
        len(eligible_buys) > 1
        and total_buy_requested > 0.0
        and total_buy_requested * buy_cost_mult > available_buy_cash + 1e-12
    )

    for code in eligible_buys:
        remaining_buy_cash = max(0.0, cash - reserved_cash)
        if use_pro_rata:
            pro_rata_cap = available_buy_cash * (deltas[code] / total_buy_requested)
            order_cash_cap = min(remaining_buy_cash, pro_rata_cap)
        else:
            order_cash_cap = remaining_buy_cash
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
                buy_cash_limit=order_cash_cap,
            )
        )
        cash = requests[-1].pop("_cash_after")  # type: ignore[assignment]

    records = pd.DataFrame(requests)
    if records.empty:
        records = pd.DataFrame(columns=RECORD_COLUMNS)
    explicit_fees = (
        float(records[["commission", "exchange_fee", "tax", "premium_discount_cost"]].sum().sum())
        if not records.empty
        else 0.0
    )
    filled = float(records["filled_notional"].sum()) if not records.empty else 0.0
    return ExecutionResult(
        records=records,
        cash_after=float(cash),
        holdings_after=holdings,
        total_fees=explicit_fees,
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
    buy_cash_limit: float | None = None,
) -> dict[str, object]:
    cash = float(cash_ref[0])
    spendable_cash = (
        max(0.0, float(buy_cash_limit)) if buy_cash_limit is not None else max(0.0, cash)
    )
    requested_notional = abs(float(delta))
    is_full_exit = (
        side == "sell" and float(target_weight) <= 1e-12 and holdings.get(code, 0.0) > 1e-12
    )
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
        "explicit_fees": 0.0,
        "implicit_slippage": 0.0,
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
    trade_day = normalize_trade_date(trade_date)
    listing_date = normalize_trade_date(instrument.get("listing_date"))
    if pd.notna(listing_date) and trade_day < listing_date:
        return _finish(base, "NOT_LISTED", cash)
    delisting = instrument.get("delisting_date")
    delisting_date = normalize_trade_date(delisting) if pd.notna(delisting) else pd.NaT
    if pd.notna(delisting_date) and trade_day >= delisting_date:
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
    if side == "buy" and _flag(row.get("limit_up", False)):
        return _finish(base, "LIMIT_UP_LOCKED", cash)
    if side == "sell" and _flag(row.get("limit_down", False)):
        return _finish(base, "LIMIT_DOWN_LOCKED", cash)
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

    # Direction-aware price-limit checks (±10% standard / ±20% STAR & ChiNext).
    limit_up_px = row.get("limit_up_price")
    if side == "buy" and limit_up_px is not None and pd.notna(limit_up_px):
        up_px = float(limit_up_px)
        if math.isfinite(up_px) and up_px > 0 and price >= up_px - 1e-6:
            return _finish(base, "LIMIT_UP_LOCKED", cash)
    limit_down_px = row.get("limit_down_price")
    if side == "sell" and limit_down_px is not None and pd.notna(limit_down_px):
        dn_px = float(limit_down_px)
        if math.isfinite(dn_px) and dn_px > 0 and price <= dn_px + 1e-6:
            return _finish(base, "LIMIT_DOWN_LOCKED", cash)
    ex_ref_raw = row.get("ex_reference_price")
    prev_close_raw = (
        ex_ref_raw
        if (ex_ref_raw is not None and pd.notna(ex_ref_raw))
        else row.get("prev_close", row.get("pre_close"))
    )
    if prev_close_raw is not None and pd.notna(prev_close_raw):
        prev_close = float(prev_close_raw)
        if math.isfinite(prev_close) and prev_close > 0:
            # Adjust unadjusted prev_close for ex-date splits/dividends so corporate
            # action price drops do not falsely trigger LIMIT_DOWN_LOCKED / LIMIT_UP_LOCKED.
            if ex_ref_raw is None or pd.isna(ex_ref_raw):
                prev_adj = row.get("prev_adj_factor")
                curr_adj = row.get("adj_factor")
                if (
                    prev_adj is not None
                    and curr_adj is not None
                    and pd.notna(prev_adj)
                    and pd.notna(curr_adj)
                ):
                    p_adj_f = float(prev_adj)
                    c_adj_f = float(curr_adj)
                    if (
                        math.isfinite(p_adj_f)
                        and math.isfinite(c_adj_f)
                        and p_adj_f > 0
                        and c_adj_f > 0
                    ):
                        prev_close = prev_close * (p_adj_f / c_adj_f)
                else:
                    div_raw = row.get("cash_per_share")
                    split_raw = row.get("split_ratio")
                    div_val = float(div_raw) if (div_raw is not None and pd.notna(div_raw)) else 0.0
                    split_val = (
                        float(split_raw) if (split_raw is not None and pd.notna(split_raw)) else 1.0
                    )
                    if (
                        math.isfinite(div_val)
                        and div_val >= 0.0
                        and math.isfinite(split_val)
                        and split_val > 0.0
                        and (div_val > 0.0 or abs(split_val - 1.0) > 1e-12)
                    ):
                        adj_ref = (prev_close - div_val) / split_val
                        if math.isfinite(adj_ref) and adj_ref > 0.0:
                            prev_close = adj_ref
            limit_pct = _resolve_price_limit_pct(code, instrument, row)
            pct_chg = price / prev_close - 1.0
            if side == "buy" and pct_chg >= limit_pct - 1e-4:
                return _finish(base, "LIMIT_UP_LOCKED", cash)
            if side == "sell" and pct_chg <= -limit_pct + 1e-4:
                return _finish(base, "LIMIT_DOWN_LOCKED", cash)

    if not is_full_exit and requested_notional < scenario.min_trade_notional:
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
        fill_notional = min(fill_notional, spendable_cash)
    shares = float(math.floor(fill_notional / price / scenario.lot_size) * scenario.lot_size)
    if side == "sell":
        held_now = holdings.get(code, 0.0)
        locked_now = float(locked_shares.get(code, 0.0)) if locked_shares else 0.0
        sellable_now = max(0.0, held_now - locked_now)
        if held_now > 0 and sellable_now <= 1e-12:
            return _finish(base, "T_PLUS_1_LOCKED", cash)
        if is_full_exit and sellable_now > 1e-12 and sellable_now * price <= capacity + 1e-12:
            shares = sellable_now
    if shares <= 0:
        if side == "buy" and spendable_cash <= 1e-12:
            return _finish(base, "INSUFFICIENT_CASH", cash)
        return _finish(base, "LOT_TOO_SMALL", cash)
    fill_notional = shares * price
    price_adjustment = (scenario.slippage_bps + scenario.impact_bps) / 10_000
    if side == "buy":
        execution_price = price * (1 + price_adjustment)
    else:
        execution_price = price * (1 - price_adjustment)
    traded_notional = shares * execution_price
    commission = (
        max(traded_notional * scenario.commission_rate, scenario.min_commission)
        if traded_notional > 0
        else 0.0
    )
    exchange_fee = traded_notional * scenario.exchange_fee_rate
    tax = traded_notional * scenario.tax_rate if side == "sell" else 0.0
    premium = traded_notional * scenario.premium_discount_bps / 10_000
    explicit_fees = commission + exchange_fee + tax + premium
    if side == "buy" and traded_notional + explicit_fees > spendable_cash + 1e-12:
        if not scenario.auto_size_down_for_fees:
            return _finish(base, "INSUFFICIENT_CASH", cash)
        fee_mult = (
            1.0
            + scenario.commission_rate
            + scenario.exchange_fee_rate
            + scenario.premium_discount_bps / 10_000
        )
        max_lots = math.floor(spendable_cash / (scenario.lot_size * execution_price * fee_mult))
        while max_lots > 0:
            cand_shares = float(max_lots * scenario.lot_size)
            cand_traded = cand_shares * execution_price
            cand_comm = (
                max(cand_traded * scenario.commission_rate, scenario.min_commission)
                if cand_traded > 0
                else 0.0
            )
            cand_exch = cand_traded * scenario.exchange_fee_rate
            cand_prem = cand_traded * scenario.premium_discount_bps / 10_000
            if cand_traded + cand_comm + cand_exch + cand_prem <= spendable_cash + 1e-12:
                shares = cand_shares
                fill_notional = shares * price
                traded_notional = cand_traded
                commission = cand_comm
                exchange_fee = cand_exch
                premium = cand_prem
                explicit_fees = commission + exchange_fee + tax + premium
                break
            max_lots -= 1
        if max_lots <= 0:
            return _finish(base, "INSUFFICIENT_CASH", cash)
        if fill_notional < scenario.min_trade_notional:
            return _finish(base, "MIN_NOTIONAL", cash, status="NO_TRADE_MIN_NOTIONAL")
    if side == "buy":
        holdings[code] = holdings.get(code, 0.0) + shares
        cash -= traded_notional + explicit_fees
        if -1e-9 <= cash < 0.0:
            cash = 0.0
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
        fill_notional = shares * price
        traded_notional = shares * execution_price
        commission = (
            max(traded_notional * scenario.commission_rate, scenario.min_commission)
            if traded_notional > 0
            else 0.0
        )
        exchange_fee = traded_notional * scenario.exchange_fee_rate
        tax = traded_notional * scenario.tax_rate
        premium = traded_notional * scenario.premium_discount_bps / 10_000
        explicit_fees = commission + exchange_fee + tax + premium
        cash_after_sell = cash + traded_notional - explicit_fees
        if not math.isfinite(cash_after_sell) or cash_after_sell < -1e-9:
            return _finish(base, "INSUFFICIENT_CASH", cash)
        holdings[code] = holdings.get(code, 0.0) - shares
        if holdings[code] <= 1e-12:
            holdings.pop(code, None)
        cash = 0.0 if cash_after_sell < 0.0 else cash_after_sell
    slippage_cost = fill_notional * scenario.slippage_bps / 10_000
    impact_cost = fill_notional * scenario.impact_bps / 10_000
    implicit_slippage = slippage_cost + impact_cost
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
            "slippage_cost": slippage_cost,
            "impact_cost": impact_cost,
            "premium_discount_cost": premium,
            "explicit_fees": explicit_fees,
            "implicit_slippage": implicit_slippage,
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
        "explicit_fees": 0.0,
        "implicit_slippage": 0.0,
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
        "explicit_fees": 0.0,
        "implicit_slippage": 0.0,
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
