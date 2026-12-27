# ETF 策略准入系统

> 当前仓库已包含可运行的 fixture admission core、三十四个独立 ETF 策略 bundle（含 COMBO A–L 全量 12 套例行纸盘组合）、analysis_v2 wheel 锁、真实 ETF 技术验证 bundle、多策略组合账本与个人 paper forward 全自动技术证据链；不提供法律授权判断、券商连接或 production 批准。

> **v3.0.0 架构冻结说明**：本仓核心引擎（`src/etf_strategy_admission/`）已进入 **Bug-only 维护冻结期**，并保留全部 18 套 `COMBO A–R` 例行模拟盘调度与历史账本；全部 ETF 策略包、候选实验、叠加器与调研压测套件已拆出至 [`etf-strategy-lab`](https://github.com/yuping322/etf-strategy-lab)（通过 `dependency/etf_strategy_lab.lock.yaml` 与 `entry_points` 按锁装入）。例行纸盘数据脚本暂留过渡，后续统一并回 `quant-data-platform` (`qdata`)。

[查看 12 套 ETF 模拟盘的调度、独立版本、策略权重与运行凭证](docs/operations/PAPER_RELEASES.md)

## 1. 项目定位

`etf-strategy-admission` 是 ETF 策略的准入、复评、paper、激活和生命周期管理项目。

它不负责挖掘因子，也不负责在本项目内搜索最优参数。ETF 研究、因子计算、候选池构建、回测原语和通用统计能力由固定版本的 `analysis_v2` 提供；本项目负责回答：

> 一个已经冻结的 ETF 策略版本，证据是否完整、交易语义是否合法、现实执行后是否仍有效、能否进入 paper/小资金，以及何时应降级或退出。

目标运行链：

```text
外部 ETF 研究候选
  -> Strategy Bundle（Card/Profile/Data Requirements/单文件策略函数）
  -> RuntimeSpec
  -> Point-in-time DataSnapshot
  -> TargetPortfolioIntent
  -> ETF Execution
  -> Order/Trade/Holdings/Rebalance Ledger
  -> Daily Portfolio PnL
  -> Strategy Review
  -> Portfolio Marginal Review
  -> Promote / Watch / DataBlocked / Reject
  -> Paper / Shadow / Small Live / Scale
  -> Degrade / Retired
```

## 2. 与相邻项目的边界

| 项目 | 责任 |
|---|---|
| `analysis_v2` | ETF 数据、因子、信号、通用回测与评估算法；通过固定版本公共 API 提供能力 |
| `short-alpha-admission` | 短周期股票策略准入；采用 tranche/固定持有期会计 |
| `etf-strategy-admission` | ETF 目标组合准入；采用目标权重、权重漂移和再平衡会计 |

依赖方向固定为：

```text
analysis_v2 pinned artifact
        ^
        |
etf-strategy-admission
```

本项目不得反向修改或直接读取相邻 `analysis_v2` 工作树内部实现；正式运行只使用固定版本、固定 hash、经过 contract tests 的发布产物。

## 3. 第一阶段明确不做

- 不编写策略研究 notebook；
- 不在本项目内搜索 ETF、因子、窗口、阈值或权重；
- 不开发真实券商路由；
- 不把 JK2BT 原始脚本直接复制进正式运行路径；
- 不声称任何策略已获准 production；
- 不将短周期股票的 `hold_days/tranche` 会计强行用于 ETF；
- 不创建第二套通用因子或行情框架。

## 4. 文档权威顺序

1. [当前状态](docs/operations/CURRENT_STATE.md)
2. [Schema 索引](schema/README.md)
3. [交易语义](docs/architecture/TRADING_SEMANTICS.md)
4. [策略生命周期](docs/architecture/STRATEGY_LIFECYCLE.md)
5. [技术设计](docs/architecture/TECHNICAL_DESIGN.md)
6. [总体架构](docs/architecture/ARCHITECTURE.md)
7. [项目结构](docs/architecture/PROJECT_STRUCTURE.md)
8. [analysis_v2 集成边界](docs/architecture/ANALYSIS_V2_INTEGRATION.md)
9. [实施计划](docs/plans/IMPLEMENTATION_PLAN.md)

若文档与代码未来发生冲突，以 Schema、已锁定版本契约、不可变 run manifest 和 `CURRENT_STATE.md` 为准。

## 5. 核心原则

1. 先登记，后评估；个人自动 forward 由 hash-bound freeze/eligibility 控制，旧 lockbox 仅兼容。
2. 策略意图、订单、成交、持仓和收益是五个不同对象。
3. ETF 策略只输出完整目标权重，不直接下单、不自行计算净值。
4. `known_at <= decision_at < execution_at` 是硬约束。
5. 工程正确、策略赚钱、允许 paper、允许 production 是四个不同结论。
6. 缺少证据时 fail closed：`DataBlocked` 或 `Watch`，不能默认通过。
7. 自动系统可以停用或减仓，不能自动扩大风险。
8. 正式运行不读取可变 `latest`，只引用明确版本和不可变 run ID。
9. 新增 ETF、因子或 Gate 不得改变执行、会计和评审语义。
10. 同类 ETF、相同跟踪指数和高度相关资产必须识别，不能伪装成分散化。

## 6. 当前完成度

当前已完成：

- 项目边界；
- 总体架构；
- ETF 交易语义；
- Strategy Card、TargetPortfolioIntent、ExecutionRecord、DailyPnL 和 Review Output Schema；
- 生命周期和定期复评制度；
- analysis_v2 集成方式；
- 分阶段实施计划；
- Python 包、CLI、fixture provider、contract tests；
- Card/RuntimeSpec/Registry、PIT Intent、ETF 执行、目标权重会计、Review/Decision、paper/periodic review 的最小闭环；
- 十二个独立策略 bundle：七个 JK2BT 代表性策略族（经典动量、R² 动量、动量+RSRS、宽基 BBI、行业轮动、低相关/EPO、NAV/IOPV 溢价折价）、一个 `analysis_v2` plain trailing-return/low-vol 基线（`etf_momentum_return`），以及四个 Batch 32 正式策略 bundle（`etf_fixed_income_plus`、`etf_all_weather_es`、`etf_multi_sleeve_macd`、`etf_contrarian_fear_greed`）；核心 wheel 不包含具体策略实现。
- `dependency/analysis_v2.lock.yaml` 已锁定 clean `analysis_v2` wheel 的版本、SHA256、API contract 和 source commit；外部环境仍需安装该 wheel 后才能通过 verifier。
- `dependency/strategy_registry.lock.yaml` 锁定全部三十四个 formal bundle 的 Card/Profile/Data Requirements/Module hash；`registry-verify --installed` 可验收已安装 wheels。
- `dependency/strategy_wheels.lock.yaml` 锁定全部十二个发布 wheel 的 distribution/version/strategy id/SHA256；发布目录必须先通过 `strategy-wheel-verify`。
- `dependency/jk2bt_strategy_sources.yaml` 记录七类策略的 JK2BT 源文件、SHA256 和参数提取 claims；`evidence-verify` 只证明源文件未漂移，不把规则等价性误报为完成。
- 外部数据 bundle 可用 `data-bundle-lock` 固定表文件/数据 frame hash，评估时用 `--require-bundle-manifest` fail closed；个人 EvidenceSet 还自动绑定 `config/data_sources.yaml` hash。
- 数据机器可用 `data-bundle-export` 按日期和策略逻辑数据集从锁定的 `analysis_v2` provider 导出 bundle；评估机只接收 Parquet + manifest，不需要下载完整研究缓存。
- 外部机器导出的 source signals 可用 `equivalence-verify` 生成 candidate；个人 forward 由 `golden-forward-prepare` 自动运行技术/AI 审计并生成 hash-bound equivalence audit，不需要用户签字。

本项目不伪造付费数据的商业授权。数据源配置在 `config/data_sources.yaml`，凭据必须由数据机自己的 secret store 提供；本项目只验证 bundle hash、schema、known_at 和 PIT 元数据。16/85/21 的盘中数据、券商/实盘连接和 production 发布不属于个人 paper forward。

## 7. Forward 4.0 个人自动流程

个人 forward 只接受 `config/personal_forward.yaml` 中的
`etf_momentum_return/v2`。在数据机生成 immutable bundle 后，程序自动生成全部技术证据：

```text
data-source-verify --config config/data_sources.yaml
golden-forward-prepare --bundle-root <immutable-bundle> \
  --candidate-report <candidate-report> --trial-census <trial-census> \
  --baseline-run <baseline-run> --release-manifest <release-manifest> \
  --output-root <technical-evidence-root>
daily-paper-run --config config/personal_forward.yaml \
  --technical-evidence-set <technical_evidence_set.json> \
  --parquet-root <immutable-bundle>
forward-book-replay
forward-periodic-review
```

无人值守部署使用 `tools/run_personal_forward_cron.sh` 和
`tools/install_personal_forward_crontab.sh`。cron 环境只需要提供数据 bundle、
candidate report、trial census 和 baseline run 的路径；审批人、reviewer 和
人工签字字段不被读取。

旧 `paper_session/2.0`、`3.0`、人工 approval 和 lockbox artifact 仅作兼容。个人样本从
2026-07-31 后的首个交易日开始；20 日预警、60 日正式结论、120 日升级评审。

## 8. 测试运行与最新加固架构（2026-12-16）

本地运行全量测试套件统一使用 `PYTHONPATH=src` 入口（无需全局安装可编辑包即可隔离运行）：

```bash
PYTHONPATH=src pytest -q
```

最新全仓审计加固（C1–C6 + C10）确立了以下默认 fail-closed 不变量：

- **Forward 4.0 与 Paper FSM（C1）**：`DailyPaperConfig.hard_risk_blocks` 默认 `True`；`rebuild_forward_state()` 将 `peak_nav`/`avg_costs`/`holding_sessions`/`peak_prices` 纳入 `_CORE_STATE_KEYS`，缺失或漂移时强制触发 `CACHE_REBUILT` 并从不可变事件链重建。
- **执行与会计（C2）**：严格现金守恒，默认 `auto_size_down_for_fees=False`，100% 仓位叠加手续费超现金时明确 `INSUFFICIENT_CASH` 拒单。
- **时间与数据契约（C3/C5）**：`max_drawdown` 对全零 NAV 返回 `-1.0`（归零回撤）；`bundle_manifest.yaml` 省略 `price_basis` 时默认 fail-closed 为 `qfq_legacy` 并阻断非空 `corporate_actions`，防止分红双算。
- **12 策略与 Card 契约（C4）**：`cards.py` 严格白名单校验 `risk_budget` 字段（`max_total_exposure`、`max_single_etf_weight`、`max_portfolio_weight`、`max_sleeve_weight`、`max_underlying_index_weight`、`max_monthly_turnover`）。
- **决策与规则板（C6）**：`build_decision_table` 在传入空 `evaluation_rule_board` 时 fail-closed 输出 `DataBlocked`（`empty_evaluation_rule_board`）。
- **机器 Schema 契约与测试 Hygiene（C10）**：`tests/unit/test_fix_c10_schema_contracts.py` 自动校验 `schema/*.schema.md` 结构、核心字段声明与运行时产物对齐，并通过 AST 守卫防止测试套件直接污染 `sys.modules`。

## qdata v2

在项目环境执行 `python -m pip install -r requirements-qdata.txt`，安装与 `routine-lake-v2-r1` 一致的固定版本。
采集脚本使用 --engine qdata 或 ETF_ADMISSION_DATA_ENGINE=qdata。auto 只选择兼容的 v2 导出器，--engine legacy 保留旧采集方式。固定模拟盘及其账本不变。
