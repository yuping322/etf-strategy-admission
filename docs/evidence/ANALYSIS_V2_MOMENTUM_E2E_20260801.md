# analysis_v2 Momentum Installed E2E Run

更新时间：2026-08-01

## 范围

本次使用锁定的 analysis_v2 `2.0.1` wheel、8 个已校验策略 wheel 和不可变
`etf_real_tencent_20260731_full_v4` bundle，新建 installed-registry 技术端到端运行。
源工作树不以 editable import 进入正式运行路径。

## 前置校验

- analysis_v2 dependency verifier：`PASS`，artifact SHA256
  `a2b3ae6d2301b53266677630348c25942c2408cd66eb2b82859e9eedef3b6f95`；
- strategy wheel verifier：8/8 `PASS`；
- installed registry verifier：8/8 `PASS`；
- data bundle verifier：6/6 tables `PASS`。

## Admission 结果

- run：`var/runs/analysis_v2_momentum_return_e2e_installed_20260801_v1`；
- run status：`COMPLETE`；
- strategy：`etf_momentum_return/v2`；
- engineering/data/capacity：`PASS/PASS/ok`；
- TargetPortfolioIntent：1,275 行；
- order/trade ledger：9,449 / 1,441 行；
- holdings：9,256 行；
- rebalance/DailyPnL：2,080 / 2,080 行；
- Decision：`Watch/Experimental`；
- 当前 defect tags：`source_equivalence_pending`、`lockbox_approval_missing`、
  `trial_census_incomplete`。

## Paper / Replay

- paper book：`var/paper/analysis_v2_momentum_return_e2e_installed_20260801_v1`；
- T/T+1 sessions：2,079 planned、2,079 settled；
- replay：`PASS`；
- replay NAV multiple：`1.5148298102300577`；
- reported NAV multiple：`1.5148298102300535`；
- 最大绝对误差：`4.218847493575595e-15`。

## Periodic / Activation

- periodic run：`var/runs/analysis_v2_momentum_return_e2e_periodic_20260801_v1`；
- recommendation：`Degrade`；
- reasons：`fill_ratio_low`、`drawdown_degrade_threshold`；
- activation plan：`var/lifecycle/analysis_v2_momentum_return_e2e_20260801_v1`；
- activation：`allowed=false`、allocation `0.0`，原因是 lifecycle 尚未激活且
  Decision 为 `Watch`。

本报告证明 installed-wheel 的技术链路从数据、Intent、执行、会计、Review、Decision
到 paper/replay、periodic 和 activation policy 可完整运行。它不把缺少字段化责任人、
授权编号、人工 equivalence 结论、trial matrix 或 lockbox 审批的对话确认改写成正式治理制品。
