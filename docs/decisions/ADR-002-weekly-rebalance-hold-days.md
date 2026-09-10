# ADR-002：周调仓的最小间隔按实际调仓日计算

- 状态：Accepted
- 日期：2026-07-31
- 范围：ETF runner 的 weekly 调度

## 决策

`rebalance.hold_days` 从上一次实际触发调仓的交易日计算，而不是从前一个
日历/行情日期计算。weekly cadence 仍按 profile 的周边界触发；若周边界之间
不足 `hold_days` 个自然日，则本次只沿用当前目标组合。

## 原因

中国交易所节假日会产生周五到周一、或长假后首个交易日的短间隔。用前一个
日历日期作为 previous 会把短间隔判断错误地应用到下一周，或把未调仓日误记为
上次调仓日，导致 admission intent 与 analysis_v2 的 `PeriodicRebalancePolicy`
不一致。

## 约束与证据

- 该规则只改变调度，不改变策略信号、执行价、会计或准入门槛。
- `_should_rebalance` 有 contract test；真实 Tencent run
  `analysis_v2_momentum_return_tencent_v7_20260731` 已覆盖节假日周。
- 运行产物不可变；旧 run 不被覆盖。
