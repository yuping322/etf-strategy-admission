# ADR-014：历史回测以 bundle 数据可得时间构造 PIT 决策

## 状态

Accepted — 2026-08-29。

## 背景

历史 admission runner 原先把无时区交易日期作为 `known_cutoff` 和
`decision_at`。新 Tencent bundle 明确记录了 `Asia/Shanghai` 时区的晚间
`known_at`，直接比较会发生 tz-aware/naive 错误；若将 cutoff 固定在收盘时，
则会错误排除实际于 20:30 才采集的数据。

## 决策

新增 `data.decision_timing_version`。`bundle_known_at/v1` 对每个决策日取所有
输入数据集的最大显式 `known_at`，并将它同时写入 `known_cutoff` 与
`decision_at`；`effective_from` 固定为下一交易日 09:30 Asia/Shanghai。任一
决策日没有显式 `known_at` 时 hard fail。旧配置使用
`historical_t_close_1600/v1` 回退，保证既有 immutable run 的可回放性。

## 后果

全历史回测可以使用真实晚间 bundle，同时满足
`known_at <= decision_at < effective_from`。此变更不修改策略、池、参数、
调仓频率、执行价格或会计逻辑；历史 run 保持不可变，不被覆盖或追认。
