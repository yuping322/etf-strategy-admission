# Evaluation Rule Board 2.0

这是 Decision 的唯一经济规则输入，采用长表：

```text
strategy_id, strategy_version, evaluation_profile, rule_id, period_label
source_board, metric_name, observed_value
promote_threshold, reject_threshold, comparator
result: PASS | WATCH | REJECT | BLOCKED | INSUFFICIENT | NOT_APPLICABLE
reason_code, evidence_status, rule_version
metrics_version, run_id, schema_version
```

聚合顺序固定为 `BLOCKED > REJECT > WATCH/INSUFFICIENT > PASS`。
