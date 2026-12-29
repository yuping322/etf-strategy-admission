# 实施计划

## 2026-12-29 · 下一阶段工作清单

[ETF 下一阶段工作计划](ETF_FORWARD_WORK_PLAN.md)列出前五个交易日的核验任务、四套研究原件、首个共同有效结算日的验收条件，以及研究索引、个人动量复盘和 20 / 60 / 120 日复评安排。

## 2026-12-29 · N/P 独立观察与证据复评

[操作手册](../operations/FORWARD_EVIDENCE_RUNBOOK.md)和[实施方案](../plans/ETF_FORWARD_EVIDENCE_PLAN.md)已归档。只读核对 A–R 和个人账，历史组合 97 条结算均未取得前瞻资格。个人账 90 份 v2 冻结指向 v1 的 DataBlocked 判决。现有记录不补认证。

新增独立观察、登记、逐成员证据校验、配对归因、事件登记、巡检与归档恢复。定时观察只读 N 的快照，独立生成 N/P 工程账。预登记入口需要四份独立研究原件，当前缺失，未开启合格计数。既有工作流、发布、标签和账本保持不变。主线修复组合政策漂移、交易日历回退及技术证据模式冲突。

隔离测试通过核心 626 项、策略插件 102 项，合计跳过 4 项。35 项注册表校验通过。已验证三日同源重放、幂等重试、缺日恢复及跨日归档还原。资格正例使用临时样例，不进入日常归档。

## 2026-12-22 · Batch Paper D–L r2（已验收）

两个运行版本各通过 37 项回归测试，主分支通过 68 项相关测试，16 个远端标签与预期提交一致。沿用 658f36f 的除权处理规则。从 D/E/H/I/K 的 3e46490 和 F/G/J/L 的 5d8df45 分别回移，仅修改缺失公司行动的合成逻辑。策略、交易规则、账本分支和历史记录保持不变。[12 月 22 日巡检](https://github.com/yuping322/etf-strategy-admission/actions/runs/51059608310)通过 16 套组合，71 项策略配置全部通过。A–L 已完成 T+1 结算，M–P 首日建档。见 [ADR-021](../decisions/ADR-021-paper-ca-backport.md)。

## 2026-12-21 · Batch Personal

个人前瞻运行时单独回移交易日历修复，保留原有策略和账本。中断恢复按实际处理交易日标记延迟结算，缺失计划继续使用工程恢复分类。已补齐回归测试，见 [ADR-019](../decisions/ADR-019-forward-recovery-timeliness.md)。

## 2026-12-21 · Batch Paper A–L 已验收

[组合清单与运行凭证](../operations/PAPER_RELEASES.md)包含 12 套模拟账本、22 个不同策略和 56 项配置。12 月 21 日全部通过，K 按原有上限截断单只标的，其余 11 套处于 READY。12 个独立标签、同日重复触发与[次日巡检](https://github.com/yuping322/etf-strategy-admission/actions/runs/50822120638)已在远端验证。定时执行时间与账本分支不变。

A–C 使用专用动量配置。首次拉取保留高低价，E、I 限定净值采集池，E、K 安装宏观依赖并分开拉取数据。工作流固定到支持 Node 24 的 Action 提交。干净代码副本测试通过 558 项，5 项因环境条件跳过。2027 年交易日历仍为暂定版本。

> Batch 0-5 已有可运行实现；Batch 6-8 已完成可运行的 fail-closed/fixture 版本；Batch 9 已完成七个 JK2BT 代表策略加一个 analysis_v2 基线 bundle、数据需求声明和 PIT DataView 迁移；Batch 10 已完成 fixture/contract 范围内的平台 Core 数据与策略数据解耦；Batch 11 已完成单文件函数入口迁移。analysis_v2 wheel lock、formal registry lock、真实 ETF 技术验证 bundle 和 JK2BT 源文件 hash manifest 已完成；个人自动 forward 不再等待人工治理签字，其他策略的完整盘中数据仍属于研究范围。

> Batch 19 已完成每日 Forward 4.0 状态机基线；Batch 21 将个人入口固定到自动 release、自动 EvidenceSet 和 personal cron。Batch 22 完成 forward 运行时硬化并生成 `personal-auto-v16`；Batch 24 修复增量 bundle PIT 类型并生成 `personal-auto-v17`；首日 engineering smoke 保持只读，不迁入新账户。

截至 2026-09-09，Batch 25 已完成交易日、PIT cutoff 与决策时点修复、release 验证和部署；
唯一 personal cron 已切换至 `personal-auto-v23`。Batch 26 已完成连续 PIT 有效历史回测，
最新 bundle 中的事后重采集尾段保持硬阻断；该期间的失败 job 和 review 保持只读，不计入
forward 样本。

## Batch 28：数据源分级与可选 NAV 延迟降级（完成，v23 已切入调度）

- 已冻结问题边界：Tencent `etf_market_daily` 是 intent、execution、accounting 的核心输入；
  Eastmoney `nav_iopv`、tracking benchmark、benchmark、index market 和 regime 是 Review
  可选输入，不能阻断未声明依赖它们的黄金动量策略。
- 已实现 `core_forward_optional_review_lag/v1`：核心行情逐 active security、逐目标交易日
  fail closed；可选数据抓取或发布延迟按实体降级为 LATE，保留上一 immutable 值，并把 target
  session、最新日期、缺失实体与抓取错误写入 hash 绑定的 bundle manifest。verifier 从实际表
  复算 readiness；required strategy dataset 的 stale/missing gate 保持不变。
- ADR-016、schema、技术政策透传、manifest contract tests 和 updater 故障回归已完成；全量
  `141 passed, 1 skipped`，ruff、mypy、lock、shell checks PASS。真实源隔离 smoke 的核心行情
  7/7、NAV 7/7、tracking 6/6 及派生数据均 READY。
- 已构建、验证并部署 `personal-auto-v23`（SHA-256
  `2dcc111e2ed67f1851f8870bd76a9c799ea21fb01f5b66983ff2a4ccf2556116`）；唯一 ETF cron
  已从 v22 切换至 v23。既有失败 job、alert、bundle 与 review 保持只读，不追认有效样本；
  生产 pointer 保持既有 2026-09-08 immutable bundle，下一次 20:30 任务开始生成 readiness 证据。

## Batch 27：Tencent 尾段 PIT 修复与工程重建（完成）

- 已修复增量 updater：`operational_capture_preserve_unchanged/v2` 在 overlap 行情值未变化时继承已有 `known_at`，新增或真实修订行使用本次采集时间；exporter、ADR-015 和 contract tests 已同步。
- 已发布 7/7 PASS 的 immutable engineering bundle：14,704 行均保留原始 `captured_at`，按 `tencent_daily_publication_model_2030/v1` 生成历史回测 `known_at`；evidence 绑定父 manifest SHA-256，并记录 245 行、35 个晚采集会话。生产 pointer 未修改。
- 已用 `backtest-all-data-v22` 和独立 v33 run 完成 2018-01-01 至 2026-08-28 全量回测：run `COMPLETE`、55/55 hashes PASS、2,100 个日观测、全样本 +57.48%；指定 2026-07-10 至 2026-08-27 区间 +3.18%、最大回撤 -3.63%。Decision 保持 `Watch/Experimental`。
- 已增加 runtime hard block：带 `pit_reconstruction.json` 的 `engineering_historical_backtest_only` bundle 必须返回 `engineering_reconstruction_not_forward_eligible`，不得用于 forward/paper。已构建并部署 `personal-auto-v22`（SHA-256 `2b9983f11cbaeb9fac1b43543e8a5894accfbfbb7dcb28bda9a5e11d5f80ce81`），release/dependency/8 wheels/installed registry 全 PASS，唯一 ETF cron 已切换；生产 bundle manifest hash 保持不变。全量验收为 `137 passed, 1 skipped`、ruff、mypy、lock 与 shell checks PASS。

## Batch 26：全历史数据回测（完成，最近 35 个会话严格 PIT 阻断）

- 范围：冻结 `etf_daily_tencent_2026-08-28` 的 2018-01-02 至 2026-08-28 全量核心数据，使用 locked `analysis_v2`、installed registry 和新 immutable run id 回测 `etf_momentum_return/v2`。
- 已修复：historical runner 不再把无时区 `as_of` 写入 `DecisionContext.known_cutoff`；`bundle_known_at/v1` 使用每个决策日输入的最大显式 `known_at`，并固定次交易日 09:30 execution time。缺失 `known_at`、未来输入或未知版本均 fail closed；ADR-014 和 contract test 已落地。
- 已验收：`backtest-all-data-v21` 的 release/dependency/8 strategy wheels/installed registry 均 PASS；全量 pytest（`135 passed, 1 skipped`）、ruff、mypy、lock 与 shell checks 通过。全量样本到 2026-08-28 的 v31 staging run 被正确 `EXECUTION_TIME_LEAK` 阻断并移入 rejected 留档。
- 已发布：连续 PIT 有效样本截至 2026-07-09 的 immutable run `analysis_v2_momentum_return_tencent_all_pit_valid_installed_v32_20260709` 为 `COMPLETE`，55 个 artifact hash 全部 PASS；2,064 个日观测、全样本 NAV +52.84%，lockbox +56.70% / Sharpe 1.89 / 最大回撤 -11.03%。2026-07-10 至 2026-08-27 的 35 个会话只能在取得逐日 immutable PIT archive 或供应商历史可得时间证据后纳入，禁止伪造/回填 `known_at`。已有 run 永不覆盖。

## Batch 25：Forward 交易日、PIT 与决策时点修复（完成，v20 已切入调度）

- 已定位：2026-08-17 至 2026-08-26 的八个工作日 cron 均完成 bundle/release/dependency/wheel/registry 预检，但 `daily-paper-run` 将 `forward_eligibility/2.0` 的 UTC ISO `valid_from`/`valid_until` 与无时区 XSHG session 直接比较，因 tz-aware/naive 冲突退出。
- 已修复：所有 eligibility 边界与目标日都投影到 `Asia/Shanghai` civil trading date；DecisionContext 的带时区 `known_cutoff` 原样传给 StrategyDataView；个人自动入口使用版本化 `post_bundle_known_at/v1`，将 immutable bundle `known_at` 记录为 `decision_at`，并在不早于下一开盘窗口时 hard fail。ADR-013 与 plan manifest 的 `decision_timing_version` 一并落地。
- 已验收：focused/full pytest（`133 passed, 1 skipped`）、ruff、mypy、lock 与 shell checks 通过；`personal-auto-v20` 的 release/dependency/8 strategy wheels/installed registry 均 PASS；周末 wrapper smoke 为 `NO_NEW_SESSION`，真实 2026-08-28 bundle 隔离交易日 smoke 为 `PASS`、`PIT=PASS`、`READY` 和有效 forward session。v19 PIT 阻断 release 已转入 rejected 留档。
- 后续版本已部署：唯一 personal cron 当前指向 v22，并复核 crontab 中只保留一条 ETF personal 任务；下一次正式观察为 2026-08-31 20:30。历史 immutable run 不覆盖、不追认为有效 forward session。

## Batch 24：增量 bundle PIT 类型修复（代码/release 完成，v17 已切入调度）

- updater 将 `known_at` 统一为显式 `Asia/Shanghai` tz-aware `Timestamp`，兼容旧 bundle 的时区时间戳列；新增混合值写 parquet 回归测试。
- 新 immutable release `personal-auto-v17`：release integrity、analysis_v2 dependency verify、8/8 strategy wheels 和 installed registry 全部 PASS。
- 2026-08-10 已在宿主机交互式终端把 crontab 从 v11 切换到 v17；下一次交易日任务需复核数据 bundle、job、settlement 和 review 是否完整。

## Batch 23：运行观察与数据更新阻断（2026-08-05）

- 2026-08-03、2026-08-04 的工作日 cron 均实际触发，但仍运行历史 `personal-auto-v11`；两次均因 `etf_market_daily.known_at` 新旧类型不一致而在 PyArrow 写 parquet 时失败。
- 两次只产生 `AUTOMATED_FORWARD_BLOCKED/data_source_update_failed` 告警，没有 daily paper job、settlement 或 review；v16 尚未调度。
- 下一步：先将 updater 的 `known_at` 统一为显式时区 `Timestamp` 并增加回归测试，重建 immutable release，再切换 crontab；在此之前不得把这两天计入 forward 样本。

## Batch 22：Forward 运行时硬化（代码完成，部署切换待宿主机权限）

已实现：

- periodic review 将 terminal `DATA_BLOCKED`/`FAILED` job、无效 recovery session 纳入数据质量分母；无效日不能被成功 PnL 过滤掉；
- 首个 forward 日期按真实 `plan_manifest.json` 判断，漏跑会物化 `MISSED_FORWARD_SESSION` engineering recovery，不会静默后移官方起点；
- personal/legacy cron 增加 analysis_v2 dependency、strategy wheel 和 installed registry preflight；
- Tencent/Eastmoney 更新失败有限重试，失败时保留旧 immutable bundle、继续写 terminal job 和 review 证据；
- installer 使用 stdin 写入并设置 30 秒超时，避免 macOS `crontab file` 调用无限挂起；
- 新增 Review 分母、terminal job、首日 recovery 和 wrapper preflight contract tests。

验收：全量 pytest、ruff、mypy、`uv lock --check` 和 shell syntax 通过；`personal-auto-v16`
release hash、analysis_v2 2.0.1 dependency verify、8/8 wheels、installed registry 和
personal wrapper Sunday smoke 全部 PASS。当前宿主机 `com.vix.cron` 在写入阶段被 SIP/权限
阻塞，需在交互式宿主机终端完成 crontab 切换后才算部署完成。

## Batch 16–20：Admission Rules v2（核心已实现）

已实现：Intent Snapshot 与三态输出、Instrument Master 2.0 合同、按 Intent 的 clone/sleeve/index/turnover 风险板、scenario role、notional fill/cost/drift 修正、产品质量 Review、规则文件加载/hash、Evaluation Rule Board、统一 Decision 优先级、Paper 推荐上限和 evaluation freeze。v2 运行不修改 `analysis_v2`，不覆盖 v1 artifact；生命周期仍需要独立人工 approval。

保留为后续增强：always-on ledger 的完整重跑、全量 forward runner 复用同一 RuleSet、核心 wheel 的进一步物理拆包。Relative Value D1/D3/D5 已生成并进入 v2 Rule Board；always-on/physical split 未完成不会被标记为策略通过。

## Batch 0：文档冻结（已完成）

交付：

- 项目边界、架构、交易语义和生命周期；
- 核心 Schema；
- Admission 配置示例；
- 第一批策略候选范围。

验收：术语一致、链接有效、不把目标状态写成已实现。

## Batch 1：包、配置和不可变对象（已完成）

交付：

- Python 包；
- Card/Config/Profile/RuntimeSpec；
- Registry；
- staging/atomic run；
- manifest/hash；
- 固定小型 contract fixtures。

验收：Card/Registry/Profile 冲突必定失败；同一输入 hash 稳定。

## Batch 2：analysis_v2 Bridge 和 Data Catalog（bridge/lock 完成，真实数据待接入）

交付：

- 固定 wheel/commit/hash；
- bridge API；
- instrument master；
- ETF 行情 catalog；
- known-at/PIT；
- data snapshot/health。

验收：无相邻源码也能运行 fixture；数据重新生成会改变 fingerprint。

## Batch 3：Intent 和 Universe（完成 fixture contract）

交付：

- TargetPortfolioIntent；
- 时点化 ETF universe；
- sleeve/clone/tracking-index 元数据；
- schema validator 和 rejection；
- 一个静态等权 fixture builder。

验收：上市历史、权重合计、clone 重复和 PIT 都有确定行为。

## Batch 4：ETF Execution（已完成最小核心）

交付：

- 目标与实际持仓差分；
- 调仓阈值、最小金额、交易单位；
- 停牌、价格缺失、涨跌停；
- ADV capacity、partial fill；
- 分组件成本；
- execution scenarios。

验收：手算小型账户逐笔一致；拒单资金保持现金。

## Batch 5：Target-weight Accounting（已完成最小核心）

交付：

- order/trade/holdings/cash/rebalance ledger；
- 权重漂移；
- DailyPnL；
- benchmark 和 sleeve attribution；
- 无杠杆与费用恒等式。

验收：PnL 可从 ledger 重建，容差 `1e-10`；scenario 独立。

## Batch 6：统一 Review（完成 fixture contract）

交付：

- 单策略、期间、年度；
- 成本、执行、容量；
- ETF clone/index/sleeve 暴露；
- Gate/Regime；
- overlap、same-crash、combo marginal；
- trial census/overfitting evidence status。

验收：缺失指标必须有 evidence status，不允许无解释空值。

## Batch 7：Decision 和生命周期（完成 fixture contract）

交付：

- 工程状态与策略结论分离；
- 版本化 decision rules；
- lifecycle recommendation；
- approval record 契约；
- fail-closed partial run。

验收：Decision 不读取行情；缺 PIT/会计时收益再高也不能 Promote。

## Batch 8：Paper 和定期复评（完成 fixture contract）

交付：

- T/T+1 两阶段 paper；
- 幂等和 hash conflict；
- longitudinal review；
- 日/周/月/季复评；
- Continue/Watch/Degrade/Kill 建议。
- CLI 已统一到 `paper_session/2.0` T 计划、显式 `paper-settle` T+1 结算和 `paper-replay` 账本重建。
- 已使用锁定 analysis_v2 installed real run 生成 2,079 个 T/T+1 paper session 并通过 replay；`scripts/build_paper_book_from_run.py` 已固化该流程，Parquet timestamp unit hash 稳定性也有回归测试。
- 已补齐 `lockbox-approve` 与 `trial-census` 不可变治理 artifact 设施；二者均 fail closed，不会从 Watch、pending 或普通观察自动制造批准/试验次数。
- 已补齐 `data-governance-signoff` 不可变治理 artifact 设施；它只接受已通过 bundle verifier 的输入，并将授权、PIT、用途、数据负责人和质量负责人绑定到 manifest hash，不替代外部签字。

验收：历史 replay 与逐日增量在容差内一致；复评不能改参数。

## Batch 9：首批 JK2BT 策略迁入（完成 bundle 骨架，待真实规则复核）

首批迁入七类代表策略：

1. 经典动量；
2. R² 动量；
3. 动量 + RSRS；
4. 宽基 BBI；
5. 行业轮动；
6. 低相关/EPO。
7. NAV/IOPV 溢价折价统计套利。

每个策略以独立 `strategies/<strategy_id>/` bundle 表达，包含 Card、Profile、Data Requirements、单文件函数入口、fixture 和测试，不复制 JK2BT 的交易和会计代码。

平台根据 Data Requirements 提供版本化、PIT-bounded 的 `StrategyDataView`；策略不直接接入行情源。

## Batch 10：平台基础数据与策略数据解耦（已完成 fixture/contract 范围）

目标：保持一份冻结数据快照，明确区分平台执行/会计/Review 所需的 Core 数据和策略信号所需的 Strategy 数据。

交付：

- Core 数据集契约与版本化字段集合；
- Data Catalog 按逻辑数据集加载、校验和记录 fingerprint；
- StrategyDataView 按策略声明暴露字段，拒绝未声明或未来数据；
- Provider 单次读取并冻结，运行数据与 snapshot 使用同一份 frame；
- 新策略在只使用既有数据集时不修改平台 Provider；新增数据集时 fail closed。

验收：Core 数据缺失阻断运行；策略需求只影响策略 View；新增逻辑数据集有明确的 provider/catalog 支持或阻断原因；固定 fixture 与 contract tests 通过。

## Batch 10：外部运行与 ETF 专用闸门（代码已完成，外部数据待发布）

已实现：

- `ParquetETFProvider`，支持在别的机器准备 bundle、评估机无网络运行；
- analysis_v2 公共 API bridge，兼容 date×symbol panel 和宽表；
- `data_requirements.yaml` 在每次运行前执行字段、最小历史、上市/退市和 PIT 校验；
- tracking error、NAV/IOPV 折溢价、跨境底层休市、regime、longitudinal、overlap、combo marginal、trial census/FDR/PBO/DSR review 原语；
- 组合 review board 在 Decision 中形成显式 Watch 原因；
- `dependency-lock` 从审核 wheel 生成版本/hash 锁，`dependency-verify` 对 pending/mismatch fail closed。

已完成的外部工程验收：analysis_v2 clean wheel 的版本/hash/API contract/source commit 已通过完整环境 verifier；八个策略的 source/installed registry 均通过 registry lock；Tencent/Eastmoney 技术 bundle 的 fingerprint、NAV、tracking benchmark 和 regime 表已通过 manifest verifier。仍需数据许可/PIT/质量签字、盘中源池补件以及 IOPV（若业务要求）等正式治理证据。

## Batch 11：单文件函数式策略迁移（已完成 fixture/contract 范围）

已实现：

- `StrategyRequest`、`IntentBuildResult` 和 core `make_target_portfolio()`；
- Card 使用 `strategy_entrypoint: module:function`；
- 八个正式策略各自一个 Python 实现文件，fixture 入口也采用函数模块；
- 删除策略 bundle 内重复的 `builder.py` 和 `support.py`；
- Registry 支持 source bundle 与已安装 wheel 的单模块函数入口；
- Runner 按 Card 的 daily/weekly/monthly cadence 调用策略，非调仓日保持上一目标，并将 Gate exposure multiplier 应用于执行目标；
- 多 wheel 安装下将 Card/Profile/Data Requirements 放入唯一资源命名空间，避免根目录资源覆盖。

验收：pytest、ruff、mypy、`uv lock --check` 通过（发布 wheel 目录存在时再启用 wheel hash test）；八个 bundle 均可构建 wheel，安装八个 wheel 后 Installed Registry 能解析八个正式 Card 和函数入口，并通过 `strategy_registry.lock.yaml`。

## Batch 12：来源证据与发布锁（工程实现完成，规则等价性待复核）

已实现：

- `dependency/analysis_v2.lock.yaml` 锁定版本、wheel SHA256、公共 API contract 和 source commit；
- `dependency/strategy_registry.lock.yaml` 锁定八个 formal bundle 的策略模块、Card/Profile/Data Requirements hash 和 entrypoint；
- `dependency/strategy_wheels.lock.yaml` 锁定八个发布 wheel 的 distribution/version/strategy id/SHA256；
- `dependency/jk2bt_strategy_sources.yaml` 固定 JK2BT 参考源文件 hash，并记录从源文件提取的窗口、阈值、调仓频率和防守资产 claims；
- 七个 JK2BT formal bundle 增加 `jk2bt_v1` profile；momentum/R²/RSRS/BBI/行业/EPO/溢价折价的 source 参数进入实际 signal branch；另有一个 analysis_v2 plain-return/low-vol bundle，fixture profile 仍保持小型 deterministic 测试语义；
- R²、RSRS、BBI、行业和 EPO 的 source branch 增加真实数据缺失时的 `DATA_BLOCKED`/明确 `NO_SIGNAL` 语义，不再悄悄用另一种因子替代；
- `evidence-verify` 验证源文件存在和 SHA256，明确区分 source integrity 与 behavioral equivalence；
- `equivalence-verify` 接收外部 source signals 与 admission intents，输出输入 hash、precision/recall/Jaccard、权重 MAE 和人工复核标记；
- `scripts/normalize_jk2bt_source_signals.py` 只把通过源运行的 JSON 转为 equivalence 输入，并对 BLOCK/NO_SIGNAL/重复键 fail closed；
- 外部评估可使用 `--installed-registry`，确保运行的是已安装 bundle，而不是可变工作树。
- `data-bundle-export` 的 optional table 文件名已与 bundle manifest/Parquet provider 对齐；analysis_v2 bridge 优先使用锁定 release 的公共 benchmark/dataset loader，缺失时返回可诊断的 fail-closed 空结果。
- 配置示例已使用存在的 Profile、显式 execution model 和不超过当前日期的 `as_of`；空 installed registry 在 CLI verifier 中返回结构化 `BLOCK`，不再抛出未处理异常。

剩余验收：在真实 ETF 数据上逐项对照 source claims，完成参数映射、无未来函数、成本和 lockbox 回测证据；未完成前策略最多进入 Watch/DataBlocked。R² 正式 profile 的权重上限变体已按 ADR-006 单独跑通诊断 run，但 source equivalence/capacity 仍未通过。七类 JK2BT 的当前真实 bundle 分项运行结果见 `docs/evidence/JK2BT_REAL_RUN_MATRIX_20260801.md`。

## Batch 13：真实制品、数据和等价性验收（真实 bundle 已完成，准入证据待补）

必须在不引入相邻源码 editable import 的评估环境完成：

- 已安装并验证 `analysis_v2.lock.yaml` 指定的 wheel；后续 immutable run 必须继续引用同一 artifact hash；
- 安装并验证八个 `strategy_wheels.lock.yaml` 制品；
- 用严格 PIT 的 Instrument Master、ETF 日行情和 benchmark 生成不可变 Parquet bundle；Tencent 数据机脚本、manifest lock/verify 已完成，正式许可与 PIT 签字待补；
- 已运行 `etf_momentum_return/analysis_v2_v2` 的真实 admission；最新 source run `analysis_v2_momentum_return_tencent_exact_v29_20260801` 与 installed-registry run `analysis_v2_momentum_return_tencent_exact_installed_v30_20260801` 均 COMPLETE、`data_status=PASS`，使用与 lock 完全一致的 analysis_v2 wheel，Decision 为 `Watch/Experimental`，硬数据错误已清除；
- 已将 `regime_daily` 接入 Runner，并按 ADR-004 的 `csi300_close_vs_sma200_v1` 生成 review-only 证据，regime board 三组均为 `ok`；
- 已将 Eastmoney NAV、六只 ETF 的跟踪指数收益和黄金 ETF 的显式 `not_applicable` 映射接入 bundle/Runner；最新 full run 的 tracking 与 premium/discount boards 均通过数据完整性检查；
- 已完成真实 source 对照（425 个调仓日、1275 条信号，precision/recall/Jaccard=1，weight MAE≈`3.45e-17`），报告为 candidate，人工复核仍未完成；
- 再为七类 JK2BT 策略逐项生成 source signal 与 admission intent 的不可变 equivalence report；
- 已核查现有 JK2BT runner 产物并发现目标策略 NAV 均为无交易零收益占位输出；必须先修复/重跑源侧 runner，取得逐调仓日标的、信号和权重，不能用该批 NAV 直接生成等价性报告（详见 `docs/evidence/JK2BT_SOURCE_OUTPUT_INVENTORY_20260801.md`）；
- 已用统一锁定 runner revision `2b567463...` 和冻结输入完成 81、17、76 号源策略全周期信号导出；81 兼容层复跑为 355/178，17 为 186/110，76 为 3,355/3,150（订单调用/正向信号）；与当前 admission intent 的正式 equivalence 仍为 `BLOCK`（classic `0.0011/0.0112/0.0010`；EPO `0.1032/0.1455/0.0643`、weight MAE `0.6787`；premium `0.7388/0.7838/0.6137`、weight MAE `0.2405`）；严格提取器已强制 current-data/Parquet/NAV loader、固定 `PYTHONHASHSEED=0` 并 fail closed。新增 raw-minute source input builder、runner frequency、冻结 minute loader、get_bars/BBI 和 JoinQuant positional-series 兼容；16 的部分池输入因缺 8 只源标的直接持久化 `BLOCK`，85 的日线全池诊断由 `source_frequency_preflight_v1` 直接阻断，85/21 仍需完整源池和盘中数据；逐标的 canonical code 清单已写入 `docs/evidence/JK2BT_INTRADAY_DATA_REQUEST_20260801.md`，raw-minute manifest 约束见 `schema/jk2bt_source_input_intraday.schema.md`，下一步需统一源池、订单事件和每日目标组合的比较语义（详见 `docs/evidence/JK2BT_SOURCE_SIGNAL_ATTEMPTS_20260801.md`）；
- 补齐 IOPV（如业务确需）、lockbox approval 和人工 equivalence review 后，才允许从 Watch 进入 Promote/Paper；显式 trial census 已在 Batch 16–18 生成，缺口不得用收益或代理数据覆盖。

Batch 13 的验收证据不是当前仓库内的测试替代品，必须同时包含制品 hash、数据 bundle manifest、运行 manifest、DailyPnL、Review 和 Decision artifacts。

## Batch 14：策略分类与差异化评价合同（已完成 fixture/contract 范围）

已实现：

- 将现有 ETF 候选按机制归为趋势/轮动、Gate/择时覆盖、组合分散化、NAV/IOPV 相对价值四类，并保留未来盘中执行 profile；分类不读取收益、不依赖策略名称；
- 新增版本化 evaluation profile，分别声明主指标和必需 Review board；带 Gate 的 rotation 自动进入 timing overlay profile；
- Runner 输出 `evaluation_contract_board`，工程 Review 与 Decision 带上 family/profile/version；缺失或样本不足的 profile board 只能产生 Watch，显式 blocked 产生 DataBlocked；
- 新增 taxonomy schema、ADR-007 和 contract tests；未凭 fixture 结果新增具体收益/Sharpe 门槛，真实数据阈值待后续 lockbox/人工 Review 证据版本化。

验收：taxonomy、Decision profile gate、Card 分类单元测试通过；完整 pytest/ruff/mypy 仍需在当前改动后复跑。

## Batch 15/19：每日 Forward Paper、HTML 与固定运行时（已完成）

已实现：

- `daily-paper-run`：T 日收盘写 `paper_session/4.0` plan；下一交易日真实 open 执行、真实 close 结算并追加 settlement；首日不结算，重复输入幂等，immutable manifest/hash 冲突阻断；
- 八策略独立 1,000,000 元账户和策略级异常隔离；RSRS/BBI/行业轮动缺完整盘中数据保持 `BLOCKED_DATA`；R2 `jk2bt_v1` 单标的权重超过 0.5 硬阻断；
- `universe_membership/1.0` 版本化 membership 注入 DataView，策略不再直接使用未过滤 Instrument Master；
- `daily-paper-report` 生成日期目录、策略页面、日期/全局索引和 `latest.html`，只从 immutable job/session artifact 渲染，包含会计指标、block 原因和本地 artifact 链接；
- 历史 Batch 19 release `20260801T221000Z-forward-v4` 生成 source、venv、core/strategy wheels 和 `etf_runtime_release/2.0` manifest；当前 personal wrapper 为 Batch 24 的 `personal-auto-v17`，具备 Asia/Shanghai、最小 PATH、单实例锁、超时、release/bundle/wheel/registry/dependency 五层 preflight 和 `state-v4/alerts`；
- 每日更新器在交易日增量拉取 Tencent 行情与 Eastmoney NAV，原子发布新 bundle 并更新指针；休市、stale、网络失败和 hash 冲突均不推进账户；
- XSHG 交易日历决定 session 与下一执行日，所有策略使用显式版本化 universe，旧 v3 artifact 不能混入 v4 root；
- `daily_paper_report/2.0` 从 plan/settlement ledger 重建 HTML 和真实 NAV/回撤 SVG，不从 `latest.html` 取数；
- 两交易日 fixture、节假日/stale/legacy-root、release mutation、cron pinning 和最小 cron 环境 smoke 已跑通；当前全量为 129 tests（128 passed、1 skipped）、ruff、mypy、lock check 和 shell syntax 全部通过；
- 目标 crontab 为工作日 20:30 运行 personal v16，日志写入 `personal-state-v4/logs/cron.log`；宿主机写入权限当前阻塞，现有历史 v11 行尚未替换。

运行边界：16/85/21 缺完整分钟源时保持策略级 `BLOCKED_DATA`；个人黄金 forward 不加载这三类策略，也不等待人工 freeze/eligibility/lifecycle approval。

## Batch 16–18：Forward 4.0、治理证据和黄金策略（工程完成）

已实现：

- `src/etf_strategy_admission/forward.py` 提供 append-only `paper_session/4.0` 计划/结算、`paper_book_state/3.0` replay cache、幂等和 hash/会计 fail-closed 校验；`daily_paper.py` 在生成新计划前先结算上一计划，并按交易日恢复漏跑 gap。
- `governance.py` 与 CLI 保留旧 official 的人工制品兼容；个人路径由 `automated_governance.py` 生成 technical policy、AI audit、等价性 audit、freeze 和 eligibility，Trial Census 必须来自显式 `trial_id` matrix。
- `config/golden_forward.yaml` 锁定 `etf_momentum_return/v2` 官方 roster；官方模式缺少任一治理输入、bundle conformance 或 release hash 时直接失败，engineering session 不计入官方样本。
- `periodic.py` 增加 20/60/120 valid-session 评审门禁，60 日阶段不使用统一 Sharpe 自动 Promote。

已完成：从 26 个 immutable v2 research runs 生成显式 trial matrix/census，并重新构建个人自动 release manifest；8 个 strategy wheel 与既有 lock 全部 PASS。

个人自动路径不再有上述人工待办；真实官方/实盘业务流程仍是独立范围。个人黄金 forward 的有效 session 从 2026-07-31 后首个交易日开始累计，未满 60 日时只输出样本不足或预警。

## Batch 21：个人 Forward 全自动技术证据（已完成）

- 新增 `automated_governance.py`，从 immutable bundle、candidate report、实际
  trial census、baseline run 和 release manifest 自动生成技术数据政策、AI audit、
  equivalence audit、Strategy Freeze、Forward Eligibility 和 Technical Evidence
  Set；所有制品 hash-bound、幂等、fail closed，不含人工审批字段。
- 新增 `config/personal_forward.yaml`，个人模式只允许黄金策略
  `etf_momentum_return/v2`，EvidenceSet 是唯一正式输入；旧 official 人工 CLI
  仅兼容，不进入个人路径。
- 新增 `config/data_sources.yaml`、source adapter preflight 和
  `data-source-verify`；Tencent/Eastmoney/付费供应商 immutable export 的端点和
  数据角色版本化，凭据不落库；Tencent 导出工具可读取该配置。
- 新增 `data_technical_policy`、`ai_audit`、`equivalence_audit`、freeze v2、
  eligibility v2、technical EvidenceSet schema 与 ADR-012。
- 数据技术政策绑定 immutable bundle 与 credential-free source config 的 hash，
  日常 runner 会拒绝 policy 与当前 bundle manifest 不一致的输入。
- AI audit 增加结构化外部模型适配器（`ETF_AI_JUDGE_COMMAND`）；默认本地可复现
  judge，外部模型超时、格式错误或置信度不足自动 BLOCK，不转人工。
- Trial Census 强制绑定显式 `trial_matrix.csv`，数据政策强制检查 market
  `known_at` 和 manifest PIT 元数据；新增无人值守 personal cron wrapper/installer。
- 已用黄金证据生成 `var/evidence/golden_momentum/automated_personal_forward_v1`
  且状态 PASS；个人 runner 对过期 bundle 返回 `DATA_BLOCKED`，不补算未来行情。
- 新增自动治理、证据 hash、数据源配置和命令行集成测试。

## Definition of Done

1. 同一 runner 可评估多个 ETF 策略；
2. Card、Profile、RuntimeSpec 是单一事实链；
3. 所有数据有 PIT、单位和 fingerprint；
4. Intent 到 PnL 可逐层重建；
5. ETF 目标权重会计不使用 fixed-hold tranche；
6. Review、Decision、Activation 权限隔离；
7. Paper 可增量、幂等、可回放；
8. 任一 hard block 都不能被收益覆盖；
9. 固定 fixtures、contract、integration tests 全部通过；
10. `CURRENT_STATE.md` 与真实能力一致。
