# ETF Strategy Admission 发布就绪复核

> 注：本文是 2026-08-01 的 legacy official 人工流程快照。个人 paper forward
> 已由 ADR-012 切换为全自动 technical evidence；最新自动证据见
> `var/evidence/golden_momentum/automated_personal_forward_v1`。

更新时间：2026-08-01

## 当前证据

| 项目 | 证据 | 结果 |
|---|---|---|
| Core 质量 | `uv run pytest -q`、`ruff`、`mypy`、`uv lock --check` | 标准环境 90 tests：89 passed、1 skipped；配置发布 wheel 目录后 90/90 passed；其余全部 PASS |
| analysis_v2 制品 | `var/evidence/analysis_v2_exact_wheel_20260801/analysis_v2-2.0.1-py3-none-any.whl` | lock hash/version/source commit 匹配；`dependency-verify` PASS |
| 源策略完整性 | `dependency/jk2bt_strategy_sources.yaml` | 6/6 PASS |
| 策略 registry | installed `registry-verify` | 8/8 PASS |
| 策略 wheel release | `var/evidence/strategy_wheels_release_20260801` | 8/8 hash PASS；配置 `ETF_STRATEGY_WHEEL_DIR` 后全量测试 90/90 PASS |
| ETF 数据 bundle | `var/evidence/etf_real_tencent_20260731_full_v4_bundle/bundle_manifest.yaml` | 6/6 tables PASS；NAV 2,087 条/ETF |
| Golden forward data bundle | `var/evidence/golden_momentum/data_bundle_tencent_20260731_v2/bundle_manifest.yaml` | 7/7 tables PASS；`etf_market_daily` 显式 T-close `known_at` |
| RSRS 补充 bundle | `var/evidence/etf_real_tencent_20260731_full_v5_index_bundle/bundle_manifest.yaml` | 7/7 tables PASS；增加 CSI300 OHLC 日线 |
| BBI/行业技术验证 bundle | `var/evidence/etf_real_jk2bt_qp_20240628_intraday_bundle/bundle_manifest.yaml` | 8/8 tables PASS；增加 30m 表，但仅覆盖 3 只 ETF 至 2024-06-28 |
| source admission | `analysis_v2_momentum_return_tencent_exact_v29_20260801` | COMPLETE；data PASS |
| installed admission | `analysis_v2_momentum_return_tencent_exact_installed_v30_20260801` | COMPLETE；data PASS |
| fresh installed E2E | `analysis_v2_momentum_return_e2e_installed_20260801_v1` | dependency/wheels/registry/bundle PASS；admission COMPLETE；paper replay 2,079/2,079 PASS；periodic/activation policy 已落盘，Decision 保持 Watch |
| installed paper/replay | `docs/evidence/REAL_INSTALLED_PAPER_REPLAY_20260801.md` | 2,079/2,079 T/T+1 sessions settled；replay PASS，NAV 最大误差 `4.22e-15`；不等同于 forward/lockbox |
| governance artifact facilities (legacy) | `data-governance-policy-approve`、`equivalence-approve`、`strategy-freeze`、`forward-eligibility-verify` | 仅兼容旧 official；个人模式不读取 |
| automated personal evidence | `var/evidence/golden_momentum/automated_personal_forward_v1` | `data_technical_policy`、AI audit、equivalence audit、freeze、eligibility、EvidenceSet 全部 PASS |
| trial census | `var/evidence/golden_momentum/trial_census/golden_momentum_trial_census_20260801_v1` | 26 个显式 immutable v2 run，`trial_census_status=populated`，已完成 |
| P0 release manifest | `var/evidence/golden_momentum/release_manifest.json` | `20260801T000009Z-p0-v3`；release hash 与 8/8 wheel lock 校验 PASS |
| source equivalence | `var/evidence/analysis_v2_momentum_tencent_v7_source_exact_20260731/equivalence_report.json` | PASS；precision/recall/Jaccard=1；仍为 candidate，待人工复核 |
| JK2BT 源信号诊断 | `docs/evidence/JK2BT_SOURCE_SIGNAL_ATTEMPTS_20260801.md` | 锁定 runner revision `2b567463...` 后，81（355/178）、17（186/110）、76（3,355/3,150）严格源运行均 PASS，但 equivalence 仍 BLOCK；提取器已支持 raw-minute/frequency/BBI 设施，16、85、21 的当前输入均在缺盘中/覆盖不足时直接持久化 BLOCK |
| JK2BT 分项真实运行 | `docs/evidence/JK2BT_REAL_RUN_MATRIX_20260801.md` | 7/7 已盘点；6 个 COMPLETE、1 个风险预算硬阻塞；BBI/行业使用覆盖受限的技术验证 bundle，不等同于行为等价性通过 |

## Legacy official 流程尚未达到准入通过

- 数据许可、PIT 和质量签字尚未形成治理 artifact。
- source equivalence 需要人工复核并明确 `verified` 或 `rejected`。
- lockbox approval、StrategyFreeze/ForwardEligibility 和 lifecycle `paper` 审批尚未存在；trial census 与 release manifest 已存在。
- 七类 JK2BT 尚未逐项完成真实 source、成本、容量和行为等价性；聚合配置在 R2
  的单标的权重上限处阻断，需研究负责人版本化风险预算/池规则。
- IOPV 仍为空；仅在业务要求盘中 IOPV 时构成阻塞。

因此最新 Decision 仍应保持 `Watch/Experimental`，不能通过修改 Card 或配置字段
绕过上述门禁。
