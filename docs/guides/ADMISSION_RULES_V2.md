# ETF Admission Rules v2

使用 `config/admission.rules_v2.example.yaml` 时，配置必须声明一个
`scenario_role: primary` 和至少一个 `scenario_role: stress`。运行会生成：

```text
intent_risk_board.csv
product_quality_board.csv
gate_counterfactual_board.csv
relative_value_episode_board.csv
evaluation_rule_board.csv
decision_table.csv
strategies/*/evaluation_freeze_record.json
```

`diversifier` 必须在 `evaluation.base_portfolio` 中绑定不可变的
`context_id`、`source_run_id`、`manifest_sha256`、DailyPnL 和 holdings 制品；
缺失或 hash 不匹配只会产生 `DataBlocked`，不会退化为单策略或 50/50 评测。

`decision_table.csv` 中的 `Promote` 仅为 Paper 建议，需另行创建
`lifecycle-approve` 制品；它不会修改 Card、roster、账户或 lifecycle status。

v1 配置仍按原规则重放，旧 run 不会被 v2 重算或覆盖。v2 只读取冻结的 ETF
DataSnapshot，并保留 Admission 侧执行与会计；不 editable import `analysis_v2`。
