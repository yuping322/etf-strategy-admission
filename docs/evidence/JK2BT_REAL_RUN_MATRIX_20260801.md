# JK2BT 真实 bundle 分项运行矩阵

更新时间：2026-08-01

本矩阵记录使用不可变 bundle
`var/evidence/etf_real_tencent_20260731_full_v4_bundle`、
`var/evidence/etf_real_tencent_20260731_full_v5_index_bundle` 和
`var/evidence/etf_real_jk2bt_qp_20240628_intraday_bundle`、source registry、
`config/admission.jk2bt.example.yaml` 的单策略运行结果。它只证明运行链路和
fail-closed 行为，不把 `Watch` 或自动化结果解释为 source 行为等价性、lockbox
或正式准入通过。

| 策略 | 运行 | data / engineering | 结果 | 当前阻塞 | 证据 |
|---|---|---|---|---|---|
| `etf_momentum_classic/v1` | `jk2bt_etf_momentum_classic_tencent_single_v1_20260801` | PASS / PASS | `COMPLETE`, `Watch` | source equivalence `BLOCK`（precision 0.0011 / recall 0.0112 / Jaccard 0.0010）；primary capacity 失败（fill ratio 0.0564）；lockbox、trial census 仍缺 | `var/runs/jk2bt_etf_momentum_classic_tencent_single_v1_20260801`；`var/evidence/jk2bt_source_signals_classic_81_locked_full_v3_20260801` |
| `etf_momentum_r2/v1` | `jk2bt_etf_momentum_r2_tencent_single_v1_20260801` | PASS / fail closed | `FAILED` | 正式 `jk2bt_v1` profile 在 2018-07-02 因 518880.SH 目标权重 1.0 超过 0.50 硬阻断 | `var/runs/.staging/jk2bt_etf_momentum_r2_tencent_single_v1_20260801/strategies/etf_momentum_r2/scenarios/next_open_base/intent_rejections.parquet` |
| `etf_momentum_r2/v1` 诊断 profile | `etf_jk2bt_r2_unbounded_diagnostic_20260801` | PASS / PASS | `COMPLETE`, `Watch` | 版本化 `jk2bt_unbounded_v2` 消除权重上限硬阻断；source equivalence 仍 BLOCK（precision 0.1156 / recall 0.2407 / Jaccard 0.0847 / weight MAE 0.2940），capacity 也未通过；不得替代正式 profile | `var/runs/etf_jk2bt_r2_unbounded_diagnostic_20260801`；ADR-006 |
| `etf_momentum_rsrs/v1` | `jk2bt_etf_momentum_rsrs_tencent_index_v2_20260801` | PASS / PASS | `COMPLETE`, `Watch` | source equivalence `BLOCK`；primary capacity 失败（fill ratio 0.0121）；lockbox、trial census | `var/runs/jk2bt_etf_momentum_rsrs_tencent_index_v2_20260801`；此前 v4 bundle 缺指数表的 BLOCK 记录仍保留在 `var/runs/.staging/jk2bt_etf_momentum_rsrs_tencent_single_v1_20260801` |
| `etf_bbi_broad/v1` | `jk2bt_etf_bbi_broad_qp_intraday_v1_20260801` | PASS / PASS | `COMPLETE`, `Watch` | 使用 2024 技术验证窗口；覆盖 3 只 ETF；source equivalence `BLOCK`，primary capacity 失败（fill ratio 0.0235），validation/lockbox、trial census 仍缺 | `var/runs/jk2bt_etf_bbi_broad_qp_intraday_v1_20260801`；bundle receipt `var/evidence/etf_real_jk2bt_qp_20240628_intraday_bundle/README.md` |
| `etf_industry_rotation/v1` | `jk2bt_etf_industry_rotation_qp_intraday_v1_20260801` | PASS / PASS | `COMPLETE`, `Watch` | 使用 2024 技术验证窗口；可用行业池覆盖不足；source equivalence `BLOCK`，primary capacity 失败（fill ratio 0），validation/lockbox、trial census 仍缺 | `var/runs/jk2bt_etf_industry_rotation_qp_intraday_v1_20260801`；bundle receipt `var/evidence/etf_real_jk2bt_qp_20240628_intraday_bundle/README.md` |
| `etf_epo_lowcorr/v1` | `jk2bt_etf_epo_lowcorr_tencent_single_v1_20260801` | PASS / PASS | `COMPLETE`, `Watch` | source equivalence `BLOCK`（precision 0.1032 / recall 0.1455 / Jaccard 0.0643 / weight MAE 0.6787）；primary capacity 技术结果为 `ok`（fill ratio 0.3946）；lockbox、trial census 仍缺 | `var/runs/jk2bt_etf_epo_lowcorr_tencent_single_v1_20260801`；`var/evidence/jk2bt_source_signals_epo17_locked_full_v9_20260801` |
| `etf_premium_discount/v1` | `jk2bt_etf_premium_discount_tencent_single_v1_20260801` | PASS / PASS | `COMPLETE`, `Watch` | strict source equivalence `BLOCK`（precision 0.7388 / recall 0.7838 / Jaccard 0.6137 / weight MAE 0.2405）；primary capacity 技术结果为 `ok`（fill ratio 0.5776）；lockbox、trial census 仍缺 | `var/runs/jk2bt_etf_premium_discount_tencent_single_v1_20260801`；source `var/evidence/jk2bt_source_signals_premium76_strict_full_v14_locked_20260801` |

## 后续动作

1. 研究负责人先决定 R2 是版本化放宽风险预算、修改 universe，还是保留该硬阻塞；禁止在 Runner 中截断或静默归一化。
2. 当前已用新锁定的 `full_v5_index` bundle 补齐 CSI300 高/低/收盘日线并重跑 RSRS；又用 JK2BT QuantsPlaybook 的 30m 技术验证 bundle 跑通 BBI/行业轮动，但该来源只有 3 只 ETF、截至 2024-06-28，正式运行仍需完整授权数据和覆盖全池的 bundle；不得把缺失数据填成空表。
3. 对其余策略分别提供 source signals，运行 `equivalence-verify` 并完成人工复核；classic、EPO、premium 已完成严格全周期源导出但仍 BLOCK，必须先统一源池和订单/目标组合语义，不能只重跑同一份比较。
4. 七个策略仍需各自的成本/容量、trial census、lockbox 和 forward 证据；本矩阵不能替代这些治理制品。
