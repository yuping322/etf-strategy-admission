# Golden forward 人工 equivalence review

候选报告：
`var/evidence/analysis_v2_momentum_tencent_v7_source_exact_20260731/equivalence_report.json`

报告技术结果为 `PASS`：precision/recall/Jaccard 均为 `1.0`，weight MAE 为
`3.4547528236865163e-17`。报告仍是 `candidate`，不能代替人工批准。

请 reviewer 逐项复核并签名：

- [ ] timing：T close 决策、T+1 open 执行和已知时点一致；
- [ ] source independence：对照源与 admission 实现独立；
- [ ] universe：候选池、上市/退市和可交易 ETF 集合一致；
- [ ] ranking：排序、并列处理和截断规则一致；
- [ ] weighting：权重公式、归一化、现金和容差一致。

Reviewer：_______________________________________________

Reviewed at（ISO-8601）：________________________________

Notes：__________________________________________________

确认后用真实 reviewer identity 运行：

```text
etf-admission equivalence-approve \
  --candidate-report var/evidence/analysis_v2_momentum_tencent_v7_source_exact_20260731/equivalence_report.json \
  --output-root var/evidence/golden_momentum/equivalence_approval \
  --strategy-id etf_momentum_return --strategy-version v2 \
  --source-evidence-id analysis_v2_momentum_return_locked_954ce3 \
  --reviewer '<真实 reviewer>' --reviewed-at '<ISO-8601>' \
  --timing-checked --source-independence-checked --universe-checked \
  --ranking-checked --weighting-checked --decision verified \
  --notes '<复核说明>'
```

`candidate_report_sha256` 会写入不可变 approval；不能修改 Card 的
`equivalence_status` 来替代该 artifact。
