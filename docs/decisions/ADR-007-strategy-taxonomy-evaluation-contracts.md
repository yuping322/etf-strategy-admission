# ADR-007：策略家族与差异化评价合同

## 状态

Accepted — 2026-08-01

## 背景

当前 ETF 候选同时包含趋势/动量、风险 Gate/择时、组合分散化和 NAV/IOPV 相对价值策略。统一使用收益、Sharpe 和回撤作为准入主指标，会把 EPO 的组合边际价值、Gate 的暴露响应和溢价折价策略的参考值完整性隐藏在同一张表里。

## 决策

保留 Card 的 `family` 作为机制分类，新增 admission-side 的版本化 evaluation profile。分类规则由固定的 `family` 和显式 Gate 推导：

- momentum/无 Gate rotation → `trend_rotation/v1`；
- timing_overlay 或带 Gate 的 rotation → `timing_overlay/v1`；
- allocation → `diversifier/v1`；
- premium_discount/arbitrage → `relative_value/v1`；
- intraday → `intraday_execution/v1`。

Runner 将合同写入 `evaluation_contract_board` 和工程 Review。Decision 只读取这些 Review artifacts：相关 board 缺失或样本不足只能产生 Watch，明确 blocked 产生 DataBlocked。该 ADR 不改变执行时点、会计定义、lifecycle 状态机或策略信号。

## 后果

- 新策略必须在导入时能够被确定性分类，并有对应 profile version；不能以策略名称或收益结果选择评价方式。
- profile 主指标和 required board 变化必须增加 profile/rule version，并运行新的 immutable run。
- 组合级策略在没有组合比较证据时不能用单策略收益替代边际贡献；相对价值策略不能用源侧 NAV/PnL 替代统一账本和 Review。

## 未决事项

各 profile 的数值阈值仍需在真实数据、lockbox 和人工 Review 证据齐备后单独版本化；本 ADR 先固定“看什么”和“缺证据如何卡住”，不凭 fixture 结果设定经济门槛。
