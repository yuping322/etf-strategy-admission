# ADR-003：analysis_v2 动量基线使用共享交易日面板

- 状态：Accepted
- 日期：2026-07-31
- 范围：`etf_momentum_return` allocation volatility

## 决策

逆波动目标权重使用按 `trade_date × security_code` 构造的共享面板，并采用
analysis_v2 的 `pct_change().tail(window).std()` 语义。暂时缺失的 ETF 行情在
该计算中遵循锁定 pandas 版本的 `pct_change` 对齐行为（不在策略层自行填充）；信号本身仍使用逐标的历史
和 PIT 截止，不读取未来行。

## 原因

逐标的先 `dropna()` 会在停牌/缺失交易日时改变窗口中的观测数，造成目标权重
与锁定 source 实现不一致。该差异不是收益或成本结果可以覆盖的实现偏差。

## 约束与证据

- 策略只构造 intent 和 observations；最终收益、成本、成交和准入状态仍由 Core
  负责。
- 回归测试验证共享面板的 allocation volatility；真实 run 与锁定
  `analysis_v2@954ce3ca...` 对照报告的 weight MAE 为 `3.45e-17`。
- 公式、Profile、Card 和 lock hash 必须一起审查；未完成人工复核前保持
  `equivalence_status: pending/candidate`。
