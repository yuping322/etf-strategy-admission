# Installed analysis_v2 真实 paper/replay 证据

## 输入

- admission run：`var/runs/analysis_v2_momentum_return_tencent_exact_installed_v30_20260801`
- strategy：`etf_momentum_return/v2`
- scenario：`next_open_components_2pct_v1`
- 输入 ledger：`target_portfolio_intent`、`order_ledger`、`execution_board`、`holdings`、`daily_portfolio_pnl`
- source wheel：锁定的 analysis_v2 `2.0.1` wheel；不从相邻源码 editable import。

## 结果

- paper book：`var/paper/analysis_v2_momentum_return_installed_v30_v2_20260801`
- script reproducibility rerun：`var/paper/analysis_v2_momentum_return_installed_v30_v3_20260801`（同一结果，未覆盖 v2）
- T/T+1 sessions：2,079 planned、2,079 settled
- replay status：`PASS`
- replay NAV multiple：`1.5148298102300577`
- reported NAV multiple：`1.5148298102300535`
- 最大绝对误差：`4.218847493575595e-15`
- periodic review：`var/runs/analysis_v2_momentum_return_installed_v30_periodic_20260801`，历史回放建议为 `Degrade`，原因是 `fill_ratio_low` 和 `drawdown_degrade_threshold`。
- activation plan：`var/lifecycle/analysis_v2_momentum_return_installed_v30_20260801`，因 `lifecycle_not_activated` 和 `decision_watch` 保持禁止激活。

## 可重复入口

```bash
uv run python scripts/build_paper_book_from_run.py \
  --run-root var/runs/analysis_v2_momentum_return_tencent_exact_installed_v30_20260801 \
  --strategy-id etf_momentum_return \
  --strategy-version v2 \
  --scenario-id next_open_components_2pct_v1 \
  --output-root var/paper/<new-immutable-paper-book>
```

脚本拒绝覆盖已有 output root，检查必需 ledger、日期、scenario，并在 replay 非 `PASS` 时失败；已在 83 日 fixture 和上述真实 installed run 上验证。历史回放不等同于 lockbox 后真实 forward period，也不替代人工审批。
