# Target Portfolio Intent Schema 1.0

Builder output status is a closed set: `READY` (complete target, including an
explicit empty clear), `NO_REBALANCE` (no new target), or `DATA_BLOCKED` (stop).
An empty frame without the status is not interpreted by the execution layer.

## 1. 语义

一组行表示一个策略版本在一个决策时点给出的完整目标组合。它不是订单、成交或持仓。

主键：

```text
run_id + strategy_id + strategy_version + intent_id + security_code
```

## 2. 必需字段

| 字段 | 类型 | 约束 |
|---|---|---|
| run_id | string | 本次运行 ID |
| schema_version | string | `target_portfolio_intent/1.0` |
| strategy_id | string | 与 Card 一致 |
| strategy_version | string | 与 Card 一致 |
| intent_id | string | 同一目标快照唯一 ID |
| as_of_date | date | 数据截止交易日 |
| signal_instance | string | close/intraday 等 |
| security_code | string | 规范 ETF 代码 |
| asset_type | string | 第一版固定 etf |
| sleeve | string | 四个标准袖套之一 |
| tracking_index_id | string | 底层指数或资产 ID |
| clone_group_id | string | 同指数/高度可替换组 |
| target_weight | float64 | `[0,1]` |
| score_raw | float64 nullable | 原始分数 |
| score | float64 nullable | 策略内标准分 |
| rank_pct | float64 nullable | `[0,1]` |
| known_at | timestamp+tz | 最晚输入可知时间 |
| decision_at | timestamp+tz | 决策生成时间 |
| effective_from | timestamp+tz | 最早执行时间 |
| rebalance_reason | string | schedule/signal/drift/risk/gate |
| gate_id | string nullable | Gate ID |
| gate_version | string nullable | Gate 版本 |
| gate_state | string | RISK_ON/NEUTRAL/RISK_OFF/NONE |
| exposure_multiplier | float64 | `[0,1]`，第一版不支持杠杆 |
| source_quality | string | 证据质量 |
| source_artifact | string | 输入 run/相对路径 |
| source_fingerprint | string | 输入指纹 |

## 3. 快照字段

同一 `intent_id` 还应有快照级 sidecar：

```text
cash_target_weight
total_risk_target
is_full_snapshot
universe_snapshot_id
profile_id
runtime_spec_hash
intent_hash
```

## 4. 时间规则

- 时区固定 `Asia/Shanghai`；
- `known_at <= decision_at < effective_from`；
- `as_of_date` 必须是已确认交易日；
- 盘中 intent 必须证明输入在执行前可知；
- 跨境底层市场休市时需标记 stale underlying 状态；
- 违反时间规则的整组 intent 拒绝。

## 5. 权重规则

- `sum(target_weight) + cash_target_weight <= 1 + 1e-9`；
- full snapshot 下当前持仓但未出现的 ETF 目标为 0；
- 同一 security 不得重复；
- 同 clone group 只能有一个代表基金，除非 Card 明确允许；
- 单 ETF、袖套和底层指数权重不得超过 RuntimeSpec；
- 未批准杠杆或 short 时权重不得为负或总暴露超过 1。

## 6. 禁止字段

```text
future_return
entry_price
filled_notional
commission
slippage
actual_weight
daily_return
nav
```

这些属于 Execution/Accounting。

## 7. Validation 输出

```text
valid_target_portfolio_intent.parquet
intent_rejections.parquet
intent_validation_summary.json
```

Rejection 必须保留原主键、rule_id、severity、message 和原始值。
