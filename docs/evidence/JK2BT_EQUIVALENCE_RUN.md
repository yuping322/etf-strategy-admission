# JK2BT 信号等价性复核

`evidence-verify` 只校验源文件未漂移；`equivalence-verify` 用于比较外部机器导出的 source signals 和本项目导出的 `target_portfolio_intent.parquet`。

两份输入至少要有：

- 日期列：`trade_date`、`as_of_date` 或 `date`；
- ETF 列：`security_code` 或 `symbol`；
- 可选 `target_weight`/`weight`，存在于两边时会计算权重 MAE。

示例：

```bash
uv run etf-admission equivalence-verify \
  --expected /data/source_signals.parquet \
  --actual var/runs/<run_id>/strategies/etf_momentum_r2/scenarios/next_open_base/target_portfolio_intent.parquet \
  --output var/evidence/etf_momentum_r2_equivalence.json \
  --strategy-id etf_momentum_r2 \
  --strategy-version v1 \
  --source-evidence-id jk2bt_etf_momentum_r2_17
```

报告包含输入 hash、signal precision/recall/Jaccard、缺失/多余信号、权重 MAE 和阈值。`PASS` 只表示导出结果在声明阈值内，仍然保留 `human_review_required: true`，不能自动把 Card 的 `equivalence_status` 改为 `verified`。
