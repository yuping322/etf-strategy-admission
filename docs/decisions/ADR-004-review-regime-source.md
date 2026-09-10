# ADR-004：Review regime 使用冻结的 CSI300 SMA200 标签

状态：Accepted（2026-07-31）

## 背景

ETF portfolio review 需要按市场状态分组观察 DailyPnL。`regime_daily` 已是可选数据集，
但 Runner 过去未加载它，导致真实运行始终产生 `regime_review_board=data_missing`。

## 决策

数据机在生成外部 bundle 时，以 CSI300 日收盘价和 200 个观测的简单移动平均生成
`regime_daily`：收盘价不低于 SMA200 为 `risk_on`，否则为 `risk_off`；前 199 个观测标为
`warmup`。规则版本固定为 `csi300_close_vs_sma200_v1`，并写入 bundle 的 source version。
Runner 只加载并校验外部冻结表，将 `regime_id` 规范化为 review board 的 `regime`；缺失、
重复日期或非法日期继续 fail closed 为 `data_missing`。

## 影响与边界

该标签只用于 Review 分组，不进入策略 signal、TargetPortfolioIntent、交易、会计或
Decision 状态。它不替代 source equivalence、lockbox、NAV/IOPV、tracking benchmark 或
trial census 证据；这些缺口仍需真实上游材料。
