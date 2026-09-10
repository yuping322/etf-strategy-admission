# ADR-009：治理政策、策略冻结与 Forward Eligibility

## 状态

Accepted — 2026-08-01。

## 决策

历史 official 流程将未来数据生产政策、人工等价性、策略冻结和 forward
eligibility 分为四类不可变 artifact。该流程现在仅保留只读兼容；个人 paper
forward 按 ADR-012 使用自动技术证据，不要求人工审批。Trial Census 仍只能
来自实际 immutable run 的显式 matrix，禁止从最终结果反推。

Forward 只能读取显式 EvidenceSet、bundle path、release manifest 和 validator
生成的 Eligibility。政策 provider/source/exporter/schema/PIT 漂移、依赖 hash
不匹配或任何 hard block 都 fail closed。

## 后果

历史 replay 不会被追认成个人 forward。个人模式只表达技术 conformance，
不提供法律授权意见或商业许可判断。
