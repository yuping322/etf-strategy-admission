# ETF Trial Census Artifact Schema 1.0

`trial_census` 只能由研究系统显式提供的 trial matrix 生成。普通策略观察日、订单数或
收益序列不能推断 `trial_count_total`。

输入至少包含：

```text
trial_id
```

可选列包括 `p_value`、`train_metric`、`test_metric`；系统会计算 FDR/PBO/DSR 的证据
状态，但不会把本地 proxy 冒充 analysis_v2 的正式统计制品。

输出为不可变 run，至少包含 `trial_matrix.csv`、`trial_census.json`、`manifest.json` 和
`run_status.json`，并记录 strategy/source evidence 标识和输入 hash。
