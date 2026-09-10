# Golden Forward Approval Packet

> LEGACY SNAPSHOT（2026-08-01）：本文是旧 official 人工审批包，不是当前个人
> forward 的待办清单。个人路径使用 `automated_personal_forward_v1` 下的
> `technical_evidence_set`，不填写或提交本文件中的 reviewer/approver 字段。

## 已验证制品

- Candidate equivalence：`var/evidence/analysis_v2_momentum_tencent_v7_source_exact_20260731/equivalence_report.json`
  - `PASS`，precision/recall/Jaccard = `1.0/1.0/1.0`
  - weight MAE = `3.45e-17`
  - 仍标记 `equivalence_status=candidate`、`human_review_required=true`
- Data bundle：`var/evidence/golden_momentum/data_bundle_tencent_20260731_v2`
  - provider/source version、采集工具 release/hash、dataset schema、adjustment/PIT policy metadata 已写入新 manifest
  - 数据覆盖至 `2026-07-31`；`etf_market_daily` 已有显式 T-close `known_at`；授权和责任人签字仍未提供
- Trial census：`var/evidence/golden_momentum/trial_census/golden_momentum_trial_census_20260801_v1`
  - 26 个显式 immutable v2 research run，`trial_id`、run manifest hash、config hash 均已绑定
- Release：`var/evidence/golden_momentum/release_manifest.json`
  - `20260801T000009Z-p0-v3`
  - `release_sha256=e5203d44456e845e41408ac09a50033349ede80ad7ba359580b994669f624057`

## 仍需真实责任人完成的动作

1. 数据负责人和质量负责人在 [数据签字单](ETF_DATA_GOVERNANCE_SIGNOFF_20260801.md) 填写真实身份、授权 ticket、PIT/用途确认和签字日期；签字前不能生成 `SIGNED` policy。
   policy 生成后必须对 `var/evidence/golden_momentum/data_bundle_tencent_20260731_v2` 运行 `data-bundle-policy-verify`。
2. 人工 reviewer 在 candidate report 上完成 timing/source-independence/universe/ranking/weighting 五项复核，并以真实 reviewer identity 运行 `equivalence-approve --decision verified`。
3. 确认 trial matrix 代表完整研究搜索空间后，再将 census 作为 freeze 输入。
4. 由生命周期审批人批准 `paper`，再运行 `strategy-freeze` 和 `forward-eligibility-verify`。

Lifecycle approver 还必须提供 immutable Decision artifact 的 `run_id`、文件
SHA256、批准人、理由和 `effective_from`。当前生命周期合同允许的进入方式是
`lifecycle-approve --from-status admission_validated --to-status paper`；
`Watch/Experimental` 是 Decision 结论，不是 lifecycle 状态，不能直接改写。

代码不会使用占位人名、虚构授权号或自动 verification 冒充上述签字；在这些输入完成前，`config/golden_forward.yaml` 的 official runner 必须保持 fail-closed。
