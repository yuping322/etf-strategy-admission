# ADR-006：R² 动量单标的权重风险预算变体

日期：2026-08-01

## 背景

JK2BT 17 号源策略在 2018-07-02 给出 `518880.SH` 目标权重 1.0，而正式
`etf_momentum_r2/jk2bt_v1` profile 的 `max_single_etf_weight` 为 0.50，因而在
Intent 校验阶段硬阻断。

## 决策

保留 `jk2bt_v1` 的 0.50 上限不变；新增 `jk2bt_unbounded_v2` 作为诊断 profile，
显式允许单标的最多 1.0。该 profile 只用于回答“源策略在不触发该治理上限时能否
跑完整链路”，不改变正式 Card、准入状态或 Decision 门槛。

## 不变量

- Runner 不截断、归一化或静默修改源策略权重；
- 两个 profile 的 hash、运行 ID 和证据目录必须独立且不可覆盖；
- 诊断 run 仍受 PIT、会计、source equivalence、lockbox 和 trial 门禁约束；
- 未经研究负责人批准，不得把诊断 profile 用于 Promote/Activation。

## 验收

使用 `config/admission.jk2bt.r2_unbounded.example.yaml` 生成 immutable run，确认
Intent 不再因 0.50 上限失败，并单独记录 source equivalence、成本、容量和治理结论。
