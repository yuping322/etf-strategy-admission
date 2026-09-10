# analysis_v2 momentum source 等价性人工复核单

对应自动报告：`var/evidence/analysis_v2_momentum_tencent_exact_card_v2_v29_20260801.json`

## 自动结果

- expected / actual signal count：`1275 / 1275`
- precision / recall / Jaccard：`1.0 / 1.0 / 1.0`
- target-weight MAE：`3.4547528236865163e-17`
- 输入 hash：expected `a3f0c63f...`，actual `9926f8d2...`
- 原始 expected 文件已冻结在
  `var/evidence/analysis_v2_momentum_tencent_exact_card_v2_20260801_inputs/expected_source_signals.csv`
  （raw SHA256 `cc3c1fb8...`；报告 hash 是规范化日期/代码/权重 frame hash）。
- 结论：`PASS / candidate`

## 人工必须确认

复核人需要逐项确认：

1. expected signals 确实来自锁定 source commit `954ce3ca5a62acebe81533e416e0a2e026a2f095`，而不是从 admission 输出反推。
2. `as_of_date`、T_close、T+1 open 的时间语义与 source 研究一致，没有未来函数。
3. 负收益过滤、top-N、并列排序和权重归一化的差异均已解释并获接受。
4. `source_momentum_real_expected_v4` 的输入数据口径与 `etf_real_tencent_20260731_full_v4` 一致。

人工结论（填写其一）：`verified` / `rejected`

复核人：________________  日期：________________  备注：________________

未填写并签署前，不得把 Card 的 `equivalence_status` 改成 `verified`。
