# ADR-001：独立 ETF 准入项目与依赖方向

- 状态：Accepted for design
- 日期：2026-07-31

## Context

现有 `analysis_v2` 负责量化研究、因子、信号、回测和评估；`short-alpha-admission` 负责短周期股票策略的准入和生命周期。ETF 轮动需要同样的治理，但其策略意图、执行规则和会计方式不同。

## Decision

创建独立 `etf-strategy-admission`：

- 复用 `short-alpha-admission` 的治理思想和证据链；
- 不直接依赖或复制其股票执行与 tranche 会计；
- 单向依赖固定版本 `analysis_v2` 的公共能力；
- ETF 策略使用 `TargetPortfolioIntent` 和目标权重会计；
- 项目自身拥有 Strategy Card、准入状态、paper 账本、activation 和生命周期记录。

## Consequences

优点：

- ETF 语义清楚；
- 不污染短周期股票项目；
- 通用能力仍由 analysis_v2 维护；
- 两个 admission 项目可以共享 Schema 思想和 contract tests。

代价：

- 需要维护独立项目和版本；
- 必须防止复制出两套 review/decision 实现；
- analysis_v2 公共 API 需要稳定版本和 bridge。

## Rejected alternatives

1. 把 ETF 直接加进 `short-alpha-admission`：股票专属条件会扩散到 ETF 路径。
2. 把生命周期状态写进 `analysis_v2`：研究框架会承担 paper、审批和 roster 等有状态职责。
3. 复制整个 `short-alpha-admission` 后修改：会形成无法同步修复的大型分叉。

