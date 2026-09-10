# ETF Execution Record Schema 1.0

## 1. 语义

一行表示某个 intent 差分形成的一笔订单请求，在一个 execution scenario 中的成交结果。

主键：

```text
run_id + scenario_id + order_id
```

## 2. 必需字段

```text
run_id, schema_version, scenario_id
strategy_id, strategy_version, intent_id
order_id, security_code, asset_subtype
trade_date, side
previous_shares, previous_weight
target_weight, requested_weight_delta
reference_price
requested_notional, requested_shares
capacity_notional, capacity_shares
filled_notional, filled_shares, fill_ratio
execution_price
commission, exchange_fee, tax
slippage_cost, impact_cost, premium_discount_cost
execution_status, reject_reason
policy_id, policy_version
```

## 3. execution_status

```text
FILLED
PARTIAL
REJECTED
NO_TRADE_DRIFT_BELOW_THRESHOLD
NO_TRADE_MIN_NOTIONAL
PENDING
EXPIRED
```

## 4. reject_reason 初版

```text
PRICE_MISSING
INSTRUMENT_UNKNOWN
NOT_LISTED
DELISTED
SUSPENDED
LIMIT_LOCKED
UNDERLYING_MARKET_CLOSED
STALE_UNDERLYING_PRICE
PREMIUM_TOO_HIGH
DISCOUNT_TOO_HIGH
ADV_MISSING
CAPACITY_ZERO
LOT_TOO_SMALL
INSUFFICIENT_CASH
RISK_LIMIT
POLICY_UNSUPPORTED
```

## 5. 不变量

- `0 <= fill_ratio <= 1`；
- `filled_shares <= requested_shares` 的绝对值；
- REJECTED 的 filled_notional/shares 为 0；
- 未成交金额不得被默认分配；
- 成本组件只扣一次；
- requested/filled/price/fees 必须可重建 trade ledger；
- Scenario 间记录完全隔离。

