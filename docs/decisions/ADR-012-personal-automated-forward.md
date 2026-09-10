# ADR-012：个人 Forward 全自动技术门禁

## 状态

Accepted — 2026-08-02。

## 决策

本项目的个人 paper forward 不再要求数据治理签字、人工 equivalence
approval、人工 trial census、StrategyFreeze/ForwardEligibility 审批或人工
lifecycle 审批。上述事项改为自动生成、自动哈希绑定、自动 fail-closed 的
技术证据：`data_technical_policy/1.0`、`ai_audit/1.0`、
`equivalence_audit/2.0`、`strategy_freeze/2.0`、`forward_eligibility/2.0` 和
`technical_evidence_set/1.0`。

AI/规则审计只负责技术证据判断，不能覆盖 bundle、PIT、hash、会计或 release
硬阻断；默认使用可复现的 `deterministic_evidence_judge_v1`，也可通过结构化
`ETF_AI_JUDGE_COMMAND` 接入模型。模型超时、输出格式错误或置信度不足自动阻断，
不转人工。
个人 forward 只允许 `etf_momentum_return/v2`，生命周期状态为
`personal_paper`，证据等级为 `automated`。

旧人工 approval、lockbox 和 official artifact CLI 保留为历史只读兼容，不是
个人 forward 的输入，也不会被自动追认或修改。

## 后果

用户只需要提供可验证的 immutable bundle、candidate report、trial census、
baseline run 和 release manifest 路径；程序自动完成审计、冻结、eligibility
和证据集。付费数据的商业授权不由本项目伪造或判断，`license_status` 仅记录
`not_assessed`，个人用途必须遵守供应商合同。
