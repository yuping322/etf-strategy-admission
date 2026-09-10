# Daily ETF Portfolio PnL Schema 1.0

## 1. 语义和主键

一行表示一个策略版本在一个交易日、一个 execution scenario 下的真实账户收益。无持仓日也必须存在。

主键：

```text
run_id + strategy_id + strategy_version + scenario_id + trade_date
```

## 2. 必需字段

```text
run_id, schema_version
strategy_id, strategy_version, scenario_id
trade_date, period_label
nav_open, nav_close
gross_return
commission_return, exchange_fee_return, tax_return
slippage_return, impact_return, premium_discount_return
net_return
benchmark_return
full_benchmark_excess
capital_matched_excess
capital_allocated, capital_invested, capital_usage, cash_weight
target_gross_exposure, actual_gross_exposure
target_tracking_error, actual_target_drift
entry_turnover, exit_turnover, gross_turnover
requested_notional, filled_notional, fill_ratio
active_positions, is_active
nav
```

## 3. 会计不变量

- 净收益等于毛收益与全部成本拖累之和；
- `capital_invested + cash = NAV`；
- 无杠杆模式 `capital_usage <= 1 + 1e-9`；
- 无持仓无交易日收益为现金收益或 0，且 `is_active=false`；
- 数据缺失不能填成 0，必须阻断或明确 mark policy；
- PnL 可由 trade、holdings、cash ledger 重建；
- NAV 可由前日 NAV 和当日净收益复利重建；
- benchmark 定义、币种和版本写入 manifest；
- 不同 scenario 各自从独立初始账户演化。

## 4. 配套账本

### order_ledger

目标差分、请求股数、有效期和状态。

### trade_ledger

成交方向、股数、价格、费用和交易时间。

### holdings

日期、ETF、股数、价格、市值、实际权重、最新目标权重、漂移和底层暴露。

### cash_ledger

现金变化、费用、分红和其他资金事件。

### rebalance_ledger

Intent、调仓前后组合、目标完成度、换手和未成交偏差。

