# 真实 ETF 准入外部门禁清单

更新时间：2026-08-01

本清单记录当前代码库之外仍需由数据、研究和治理责任人提供的证据。它不把
`Watch` 或自动化 `PASS` 误写成准入通过；所有补件都必须写入新的 immutable run，
不得覆盖已有 run。

## 必须补齐的制品

| 门禁 | 必需制品 | 验收方式 | 当前状态 |
|---|---|---|---|
| analysis_v2 制品 | 与 `dependency/analysis_v2.lock.yaml` 完全一致的 wheel；版本 `2.0.1`、source commit `954ce3ca5a62acebe81533e416e0a2e026a2f095`、SHA256 `a2b3ae6d2301b53266677630348c25942c2408cd66eb2b82859e9eedef3b6f95` | `uv run etf-admission dependency-verify --lock dependency/analysis_v2.lock.yaml --artifact var/evidence/analysis_v2_exact_wheel_20260801/analysis_v2-2.0.1-py3-none-any.whl` | PASS；已安装到 source/installed 隔离环境 |
| 数据治理 | Tencent 行情、Eastmoney NAV 的许可/用途、抓取时间、时区、复权口径、PIT 和质量签字 | [数据治理签字单](ETF_DATA_GOVERNANCE_SIGNOFF_20260801.md)；先执行 `data-bundle-verify`，再用 `data-governance-signoff` 绑定 bundle manifest hash | 签核设施已完成；当前技术事实已核验，责任人未签 |
| source 行为等价 | 外部 source signals、输入 hash、intent 对照、人工复核结论 | `var/evidence/analysis_v2_momentum_tencent_exact_card_v2_v29_20260801.json` + [人工复核单](ANALYSIS_V2_MOMENTUM_HUMAN_REVIEW_20260801.md)；复核后从 `candidate` 更新为 `verified` 或 `rejected` | 自动指标 PASS，人工复核待办 |
| lockbox | 固定回测结束日、锁定后不可改参数/池/门禁的审批记录 | `lockbox-approve` 校验 Promote、equivalence verified、无 hard block，并把 approval 与 run manifest/hash 互相引用 | 设施已完成；当前真实 Decision 为 Watch/pending，命令 fail closed，尚无批准 artifact |
| trial census | trial 期间每个策略/账户/日期的目标、订单、成交、DailyPnL 和异常计数 | `trial-census` 只接受显式 `trial_id` matrix，生成不可变 census artifact | 设施已完成；上游显式 trial matrix 尚未提供 |
| forward period | lockbox 结束后的真实、PIT 合法观测期 | 新建 run，`forward_result` 不再是 `missing` | 当前配置截至 2026-07-31，尚无后置窗口 |
| JK2BT 全量行为 | 七类 JK2BT 各自的 source signal、成本、容量和 intent equivalence | 每类独立报告；不能用 momentum 的报告代表其他策略 | 技术分项运行已盘点（见 [运行矩阵](JK2BT_REAL_RUN_MATRIX_20260801.md)）；统一锁定 runner 后 classic、17 号和 76 号源运行均 PASS，但 equivalence 仍 BLOCK（classic `0.0011/0.0112/0.0010`；EPO `0.1032/0.1455/0.0643`、weight MAE `0.6787`；premium `0.7388/0.7838/0.6137`、weight MAE `0.2405`）；各技术 run 已生成 execution/cost/capacity board，其中 classic、RSRS、BBI、行业和 R2 capacity 失败，EPO/premium 技术 capacity 为 `ok`，均不能替代正式治理批准；16 号识别 `60m` 后缺盘中输入直接 BLOCK，85 日线全池诊断已由频率前置检查直接 `BLOCK`（源声明 `30m`），85/21 仍需完整源池/盘中数据；R2 正式 profile 仍硬阻断，版本化诊断 profile 已跑通但 source equivalence、capacity、trial/lockbox 仍未通过；正式成本/容量审批、trial/lockbox 证据未完成 |

## 已完成的本地工程证据

- `var/evidence/etf_real_tencent_20260731_full_v4_bundle/bundle_manifest.yaml`：6/6 tables PASS；每只 ETF 2,087
  条 NAV 历史，六只 ETF 有 tracking benchmark，黄金 ETF 显式为
  `not_applicable`，regime board 三组均为 `ok`。
- source run `analysis_v2_momentum_return_tencent_exact_v29_20260801` 与
  installed-registry run `analysis_v2_momentum_return_tencent_exact_installed_v30_20260801`：
  均 `COMPLETE`、`data_status=PASS`，Decision `Watch/Experimental`。
- 七类 JK2BT 的最新真实 bundle 分项结果见
  [JK2BT 真实运行矩阵](JK2BT_REAL_RUN_MATRIX_20260801.md)；其中三个策略完成技术运行，
  一个策略触发版本化风险预算硬阻塞，三个策略因 profile 要求的数据集缺失而 fail closed。
- 16/85/21 的盘中数据补件规格和当前覆盖计数见
  [JK2BT 盘中数据补件单](JK2BT_INTRADAY_DATA_REQUEST_20260801.md)；该输入必须由数据机器提供，
  不能在评估机用日线或填充数据替代。
- `uv run pytest -q`、`uv run ruff check .`、`uv run mypy src`、`uv lock --check`
  均通过（标准环境 90 tests，89 passed、1 skipped；配置 `var/evidence/strategy_wheels_release_20260801` 后 90/90 passed）。

## 推荐补件顺序

1. 对 full bundle 完成数据治理签字和 source 人工复核；发现口径问题时重新导出
   bundle，不在评估机改 Parquet。
2. 由治理责任人审批 lockbox，随后生成 trial census 和 forward-period run。
3. 最后按七类 JK2BT 分别补齐 source equivalence、成本和容量证据；R2 当前的
   `518880` 单标的 1.0 权重超过 profile 的 0.5 上限，需由研究负责人决定并版本化
   调整 universe/profile 或风险预算，不能在 Runner 中静默截断。
