# 文档索引

## 上游规范（`yuping322/investment-platform`）

本项目是平台分层里的 L3 业务账户，准入门槛和资本授权归平台所有。以下文档在
`investment-platform` 仓库，本仓库文档与之冲突时以上游为准：

- `docs/profit_objectives/00_common_framework.md`：G0–G7 阶段、E0–E6 证据等级、默认准入门槛（Accepted）。
- `docs/architecture/portfolio-coordination.md`：`AdmissionDecision`、`PortfolioRelease` 与资本分配；
  账户不能签发自己的准入决定（Accepted）。
- `docs/architecture/strategy-admission-framework.md`：项目侧准入证据、判定词汇、期间切分、
  evaluation freeze、生命周期与批准记录（Proposed）。本仓库的 RuleSet、freeze 和 11 态生命周期是它的
  主要来源。
- `docs/architecture/strategy-project-template-system.md`：新策略项目的工程骨架（Proposed）。

当前已知差距（不要求立即改造）：本仓库尚未对接平台 `AdmissionDecision`，批准记录的有效期与过期
行为、门槛延后的到期机制、`period_spec` 作为独立版本化文件都还没有实现。

## 入门

- [README](../README.md)：项目定位、边界和原则。
- [大白话说明](guides/PLAIN_LANGUAGE_OVERVIEW.md)：从研究候选到退出的完整过程。
- [当前状态](operations/CURRENT_STATE.md)：今天实际完成了什么。

## 架构

- [总体架构](architecture/ARCHITECTURE.md)
- [项目结构](architecture/PROJECT_STRUCTURE.md)
- [交易语义](architecture/TRADING_SEMANTICS.md)
- [策略生命周期](architecture/STRATEGY_LIFECYCLE.md)
- [技术设计](architecture/TECHNICAL_DESIGN.md)
- [analysis_v2 集成边界](architecture/ANALYSIS_V2_INTEGRATION.md)

## Schema

- [Schema 索引](../schema/README.md)
- [Strategy Card](../schema/strategy_card.schema.md)
- [Target Portfolio Intent](../schema/target_portfolio_intent.schema.md)
- [Execution Record](../schema/execution_record.schema.md)
- [Daily Portfolio PnL](../schema/daily_pnl.schema.md)
- [Review Outputs](../schema/review_outputs.schema.md)
- [JK2BT 信号等价性复核](evidence/JK2BT_EQUIVALENCE_RUN.md)
- [JK2BT ETF 研究库存与迁移边界](evidence/JK2BT_ETF_INVENTORY.md)
- [外部机器运行与数据 Bundle](guides/EXTERNAL_DATA_RUN.md)

## 决策与计划

- [ADR-001：独立项目与依赖方向](decisions/ADR-001-project-boundary.md)
- [实施计划](plans/IMPLEMENTATION_PLAN.md)
- [Admission 配置示例](../config/admission.example.yaml)
- [analysis_v2 plain-return 基线 fixture](../config/admission.analysis_v2.fixture.yaml)
