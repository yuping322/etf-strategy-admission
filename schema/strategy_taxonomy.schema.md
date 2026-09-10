# ETF Strategy Taxonomy and Evaluation Contract 1.0

## 1. 作用

策略 `family` 描述策略的主要机制；`evaluation_profile` 描述准入时必须验证的主张。两者不能混用：同一个 family 可能因为是否有 Gate 而采用不同的评价 profile。

当前 profile：

| Profile | 当前策略 | 评价重点 | 必须存在的 Review board |
|---|---|---|---|
| `trend_rotation/v1` | 经典动量、R² 动量、plain return/low-vol、无 Gate 的轮动 | 成本后持续性、换手、回撤、市场状态 | `execution`、`exposure`、`regime` |
| `timing_overlay/v1` | BBI、带 Gate 的 RSRS | 风险暴露响应、回撤保护、Gate 误判、机会成本 | `execution`、`exposure`、`gate`、`regime` |
| `diversifier/v1` | EPO/低相关配置 | 组合边际贡献、同亏、相关性、集中度 | `execution`、`exposure`、`overlap`、`combo_marginal` |
| `relative_value/v1` | NAV/IOPV 溢价折价 | 参考值完整性、价差收敛、成交容量、持仓风险 | `execution`、`exposure`、`premium_discount` |
| `intraday_execution/v1` | 未来盘中策略 | 时点一致性、可成交性、冲击、现实衰减 | `execution`、`exposure`、`longitudinal` |

`family` 不是策略名称，也不是收益标签。分类依据为 Card 的 `family` 和 `signal_definition.gate.gate_id`，不读取收益结果，不允许策略模块自行声明以绕过平台契约。

## 2. Review 不变量

- 评价 profile 和 profile version 写入 `evaluation_contract_board`、工程 Review 和 Decision。
- 必须 board 缺失或 `insufficient_sample/data_missing` 时，Decision 最多为 `Watch`，不得因收益较高而 Promote。
- 必须 board 出现 `blocked` 时，Decision 为 `DataBlocked`；数据、PIT、执行或会计硬错误不能被收益覆盖。
- profile 版本、主指标或 required board 变化必须增加 profile version，并作为新的 rule/contract 证据运行；不覆盖不可变 run。
- `evaluation_contract_board` 只记录声明的评价合同，不计算收益、不修改 Intent、账本或生命周期状态。

## 3. 当前边界

`overlap` 和 `combo_marginal` 是组合级证据。单策略运行没有可比较的组合时，应保留缺失/不适用证据，不将单策略 Sharpe 代替边际贡献。`relative_value` 的 premium/discount board 使用统一评审侧 NAV/IOPV，不把外部或源侧 NAV/PnL 当作正式准入收益。
