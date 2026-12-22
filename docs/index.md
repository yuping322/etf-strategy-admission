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
- [Paper 例行发布对照表](operations/PAPER_RELEASES.md)：COMBO A–L 模拟盘发布清单、钉住版本、定时与验收回执。
- [20/60/120 日例行前瞻与赛马淘汰计划](operations/ROUTINE_FORWARD_REVIEW_PLAN.md)：首日验收、20 日预警、60 日精简至 2–3 套主力及 120 日实盘门禁。
- [策略准入与 12 年压测台账](strategy_admission_ledger.md)：注册策略分层与三档组合（COMBO G/H/I）实证结果（当前注册表共 34 策略）。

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
- [Evaluation Rule Board 2.0](../schema/evaluation_rule_board.schema.md)
- [Forward Session 4.0 / State 3.0](../schema/forward_session.schema.md)
- [Dataset Readiness & Bundle Manifest](../schema/dataset_readiness.schema.md)
- [Instrument Catalog](../schema/instrument_catalog.schema.md)
- [Corporate Actions](../schema/corporate_actions.schema.md)
- [Portfolio Policy](../schema/portfolio_policy.schema.md)
- [JK2BT 信号等价性复核](evidence/JK2BT_EQUIVALENCE_RUN.md)
- [JK2BT ETF 研究库存与迁移边界](evidence/JK2BT_ETF_INVENTORY.md)
- [外部机器运行与数据 Bundle](guides/EXTERNAL_DATA_RUN.md)

## 决策与计划

- [ADR-001：独立项目与依赖方向](decisions/ADR-001-project-boundary.md)
- [ADR-007：策略分类与评价合同](decisions/ADR-007-strategy-taxonomy-evaluation-contracts.md)
- [ADR-008：Forward 4.0 会话状态机](decisions/ADR-008-forward-session-state-machine.md)
- [ADR-010：Admission Rules v2](decisions/ADR-010-admission-rules-v2.md)
- [ADR-012：个人全自动 Forward 流水线](decisions/ADR-012-personal-automated-forward.md)
- [ADR-013：个人 Forward 决策时点（post_bundle_known_at/v1）](decisions/ADR-013-personal-forward-decision-timing.md)
- [ADR-014：历史回测 known_at 时点契约](decisions/ADR-014-historical-backtest-known-at-timing.md)
- [ADR-016：核心与可选数据就绪分级](decisions/ADR-016-core-and-optional-data-readiness.md)
- [ADR-017：原始价、复权因子与公司行为](decisions/ADR-017-raw-price-adj-factor-and-corporate-actions.md)
- [ADR-018：多策略组合账本与风控上限](decisions/ADR-018-multi-strategy-portfolio-ledger-and-risk-caps.md)
- [实施计划](plans/IMPLEMENTATION_PLAN.md)
- [Admission 配置示例](../config/admission.example.yaml)
- [analysis_v2 plain-return 基线 fixture](../config/admission.analysis_v2.fixture.yaml)

## 测试与质量门禁

- 全量测试入口：`PYTHONPATH=src pytest -q`
- 机器 Schema 契约测试：`tests/unit/test_fix_c10_schema_contracts.py`（覆盖 `daily_pnl`、`evaluation_rule_board`、`forward_session`、`dataset_readiness`、`strategy_card`、`execution_record`、`target_portfolio_intent` 与 `sys.modules` 污染守卫）
