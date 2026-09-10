# analysis_v2 momentum baseline equivalence

历史 v1 deterministic fixture 已完成自动等价性候选证据（保留为不可变历史产物）：

- strategy: `etf_momentum_return/v1`
- source evidence: `analysis_v2_etf_momentum_return_v1`
- comparison date: `2026-04-27`
- source implementation: `analysis_v2.domain.etf.strategies.MomentumReturnStrategy`
- admission implementation: `strategies/etf_momentum_return/etf_momentum_return.py`
- precision/recall/Jaccard: `1.0 / 1.0 / 1.0`
- target-weight MAE: approximately `3.2e-15`
- immutable report: `var/evidence/analysis_v2_source_fixture_20260731/equivalence_report.json`

该报告的 `status` 为 `PASS`、`equivalence_status` 为 `candidate`，并明确要求人工复核。它证明的是同一 deterministic fixture 输入上的信号一致性，不代表真实 ETF 数据、lockbox 或 production 准入已经通过；在人工复核完成前不得把 Card 的 `equivalence_status` 改为 `verified`。

真实外部 bundle 的对照也已完成：

- run: `var/runs/analysis_v2_momentum_return_tencent_v7_20260731`
- immutable report: `var/evidence/analysis_v2_momentum_tencent_v7_source_exact_20260731/equivalence_report.json`
- 425 个调仓日、1275 条目标信号；precision/recall/Jaccard 均为 `1.0`
- target-weight MAE 为 `3.45e-17`；report 为 `PASS` / `candidate`

该真实 run 的 Decision 仍为 `DataBlocked`，因为 review、lockbox 和人工等价性确认尚未具备；任何收益结果都不能覆盖这些硬阻塞。

2026-08-01 精确制品复跑已更新为：

- source run: `var/runs/analysis_v2_momentum_return_tencent_exact_v29_20260801`
- installed run: `var/runs/analysis_v2_momentum_return_tencent_exact_installed_v30_20260801`
- immutable report: `var/evidence/analysis_v2_momentum_tencent_exact_card_v2_v29_20260801.json`
- 两套运行均使用 lock 中 SHA256 为 `a2b3ae6d...` 的 `analysis_v2==2.0.1` wheel；报告仍为
  `PASS` / `candidate`，等待人工复核。
