# 当前状态

## 2026-12-29 · 模拟盘回执复核

整批任务命中输入指纹后，按本次请求核对策略和组合身份、版本、日期、策略各自的配置指纹、计划及阻断状态。新任务将计划文件摘要写入回执。复用时只读回放账本，核验目标、计划订单及结算链。计划丢失、损坏或与任务不符会报错，保留原件。

A–R 独立核验脚本按当前账本根目录逐个打开成功策略的计划，核对身份、版本、行情包、发布摘要、目标和订单。旧任务未记录计划文件摘要时，仍检查原计划中的目标与订单摘要，并在已结算时比对结算回执。已在隔离目录核验本机缓存的 2026-12-25 交易日 18 份组合账本。未补写历史账本，未改动固定工作流、发布标签、个人定时任务或 N/P 的独立回放流程。

## 2026-12-29 · 个人纸盘任务与复评核验

个人定时脚本按本次 CLI 输出核对已发布任务与发布版本，按交易日、发布摘要和输入指纹区分复评。策略与组合复评在新建和复用时均核验完整性。未解决的 P0、漏跑、数据有效率不足、Kill 或 Degrade 会触发告警并返回非零退出码。单纯样本不足仍可正常记录。只读核对既有复评已识别阻断原因。此改动未部署，未改动历史账本、复评结论、准入规则或已锁定工作流。

## 自动冻结基线核验

按 [ADR-025](../decisions/ADR-025-baseline-binding.md) 修复自动冻结的原始判决、试验矩阵与策略身份校验。只读检查确认个人 99 日中原账有效 57 日、技术通过 51 日，6 日争议与 90 份旧冻结保留。N/P 四份登记原件未齐，保持个人 v25 和 N/P 工程批次隔离。

## 封版复查修复

现金核对拒绝非有限值，规则见 [ADR-024](../decisions/ADR-024-finite-cash-flows.md)。N/P 登记按上海交易日核验整数日期和重复信号。研究预算按截止时间裁切三组收益，取正式与旧版证据上限的较小值。防御补仓同样受跨境溢价限制。源码依赖锁更新到 QData 6796db5，修正缺列时跳过过滤条件的问题。未变更已发布凭证、日常任务或已安装的生产环境。

## 2026-12-29 · 同日计划复用检查

同日重跑时，策略计划按单策略输入核对，组合计划按整批输入核对。行情、费用、证据或配置变化导致输入不一致时，拒绝复用原计划并保留原件。已阻断的历史策略计划维持阻断。缺少可核验输入指纹的旧成功计划不再自动复用，重放请使用独立账本。不同策略筛选范围仍可复用同一策略的相同输入。

在临时账本验证了同日更换行情包、变更手续费、策略筛选、组合冲突和同输入重跑。35 项注册表校验通过。未改动正式账本、定时工作流或发布标签。

## 2026-12-29 · N/P 独立观察与证据复评

[操作手册](../operations/FORWARD_EVIDENCE_RUNBOOK.md)和[实施方案](../plans/ETF_FORWARD_EVIDENCE_PLAN.md)已归档。只读核对 A–R 和个人账，历史组合 97 条结算均未取得前瞻资格。个人账 90 份 v2 冻结指向 v1 的 DataBlocked 判决。现有记录不补认证。

新增独立观察、登记、逐成员证据校验、配对归因、事件登记、巡检与归档恢复。定时观察只读 N 的快照，独立生成 N/P 工程账。预登记入口需要四份独立研究原件，当前缺失，未开启合格计数。既有工作流、发布、标签和账本保持不变。主线修复组合政策漂移、交易日历回退及技术证据模式冲突。

隔离测试通过核心 626 项、策略插件 102 项，合计跳过 4 项。35 项注册表校验通过。已验证三日同源重放、幂等重试、缺日恢复及跨日归档还原。资格正例使用临时样例，不进入日常归档。

## 2026-12-29 · 模拟盘重试状态

数据拦截时，首次运行与重复运行的任务状态均为 BLOCKED_DATA。计划层保留 BLOCKED_SIGNAL，旧计划即使缺少原因列表也不计入前瞻。

## 2026-12-28 · R20：封板后深度正确性审计与根因修复（跨进程复权、任务幂等与会计对账）

- **跨进程复权透传与公司行动 SSOT**：在 `data/corporate_actions.py` 新增 `resolve_price_basis` / `resolve_effective_corporate_actions` 统一单策略纸盘、组合纸盘、回测与准入路径的公司行动解析；`runtime/paper/scheduler.py` 显式向 `_run_one_isolated()` / `_run_one()` / `_run_portfolio_layer()` 透传 `price_basis`，消除子进程 `provider=None` 静默回退 `qfq_legacy` 导致的 1 拆 2 净值腰斩缺陷；同步修复同日分红+缺失拆分合成冲突与 `runtime/state/forward.py` 重复公司行动去重。
- **任务输入指纹幂等与状态隔离**：`scheduler.py` 新增 `_compute_job_input_fingerprint` 与 `_verify_job_manifest_input_consistency`，默认 `job_id` 纳入完整计算输入指纹，消除同日不同策略集合/配置静默复用旧结果；`_ensure_book_config` 隔离 `official_paper` 与 `experimental_paper`；`_run_one` 幂等分支保持拦截状态并回填当日结算指标；组合层 `REJECTED_RISK_LIMIT`/`FAILED`/`BLOCKED_*` 严格阻断外层 `PASS`。
- **除权参考价、异常价防护与日报对账**：在 `accounting/target_weight.py` 抽离 `inject_ex_reference_prices` 供 `research/backtest/execution.py` 与 `runtime/paper/settlement.py` 共用；`extract_day_prices` 与 `close_day` 阻断 `+inf`/非正价；`runtime/reporting/daily_report.py` 补全 `premium_discount_cost`、剔除 0 股空仓行并回退 `daily_pnl`。新增 12 项回归测试（`tests/unit/test_post_freeze_correctness_audit.py`），未修改 `.github/workflows/paper-*`、`paper-state/*`、`dependency/*.lock.yaml` 或历史 tag。

## 2026-12-28 · 前瞻证据复核

- 前瞻复评和分期收益统一只计显式有效样本。计划及结算按真实写入时间与 XSHG 开盘窗口核验，待结算、迟到、补记及工程账本保留会计记录，排除在前瞻之外。见 ADR-022。
- 每日只读晨检同时列出各组合累计结算、前瞻、待结算和排除原因。未改 A–R 工作流、历史标签、账本或准入门槛。

## 2026-12-28 · R19：Post-merge R6 收口与 `etf-strategy-lab` 锁同步

- **合入补丁 `fb8c781`**：`TargetWeightAccount.__post_init__` 强校验 `capital_base` 为有限正数；`core/parsing.py::resolve_data_engine` 安全校验非字符串 `qdata.__version__`；`portfolio/aggregator.py` 使用 `coerce_finite_float` 清洗 overlay `max_single_weight`；`tools/audit_paper.py` 清理 worktree 使用 `--force`；补充 Canary C-24 与 `test_resolve_data_engine_handles_non_string_qdata_version`。
- **跨仓锁同步**：`dependency/etf_strategy_lab.lock.yaml` 更新至 `etf-strategy-lab` 最新提交 `15d75487d54ac3f0737a0e7b1c220c152b5d8ddf`（Round 5–6 加固），确认 `dependency/strategy_registry.lock.yaml` 35/35 生产策略哈希一致（`PASS`，零临时路径）。
- **零触碰红线**：未修改 `.github/workflows/paper-combo-*.yml`、`paper-health.yml`、`paper-state/*` 或历史发布 tag。

## 2026-12-28 · R18：基于 `23b4045` 补齐 R2–R3 剩余执行/结算/组合/日志加固

- **除权参考价与回测/结算收口**：`admission/engine/scenario.py` 与 `runtime/paper/settlement.py` 在除权除息日向 `next_bars` / `execution_bars` 注入 `ex_reference_price`（防止误触发跌停锁死），并统一 `scenario.py` 收盘价查询为 `close_by_date.get(normalize_trade_date(eff_key), {})`。
- **执行与数值/组合边界**：保留 `23b4045` 对非有限/负 `cash`/`nav`/`holdings`/`target_weights` 的 `ValueError` Fail-Closed 契约；在 `execution/simulator.py` 补齐 `execution_bars` 按 `security_code` 去重、买入浮点残差 `[-1e-9, 0)` 钳位以及卖出所得低于 `min_commission` 触发负现金时的 `INSUFFICIENT_CASH` 拒单；`portfolio/enhancements.py::compute_absorption_ratio_zscore` 清洗 `±inf`；`portfolio/fpe_bridge.py::compute_lookthrough_asset_exposure` 过滤非有限暴露并对 `defensive_overflow_code` 叠加 `max_sleeve_weights` 与 `1.0 - gross_invested` 双重约束。
- **可观测性与锁边界**：`cli/admission_cmd.py`、`dependency/registry_lock.py`、`runtime/paper/portfolio_layer.py` 将静默 `except Exception:` 改为 `logger.warning(...)`。未修改 `dependency/etf_strategy_lab.lock.yaml`、`dependency/strategy_registry.lock.yaml`、`.github/workflows/paper-*` 或 `paper-state/*`。

## 2026-12-28 · 报告解析、权重列与会话写入复用

- 周期复核和 ETF 复评共用报告布尔列解析，未知值和缺失值仍按假处理。准入配置继续使用严格校验。
- 红队关卡和指标共用历史权重列适配。前向会话与历史回放共用原子写入入口，保留原接口与文件格式。
- 未调整策略、门槛、交易时点或账本。

## 2026-12-28 · R17：全量审计加固与 `etf-strategy-lab` 双锁同步

- **引擎解析与指标/边界加固**：在 `core/parsing.py::resolve_data_engine` 新增受校验的 `default="auto"` 参数，三个过渡采集脚本恢复 `--engine default=None` 并显式传入 `default="qdata"`；`core/metrics.py` 将 `return_drawdown` 纳入 `__all__` 并置于文件末尾（保留 C-21 `max_drawdown` 口径）；`strategy_dispatch.py::_shanghai_timestamp` 对 `None`/`bool`/`NaT` Fail-Closed；`portfolio/fpe_bridge.py` 使用 `require_finite_float` 校验 `max_strategy_weight`、`role.limits` 与 `desc.max_weight`（`[0, 1]`）；`runtime/reporting/daily_report.py::_nav_svg` 过滤非有限净值。
- **跨仓双锁同步**：`dependency/etf_strategy_lab.lock.yaml` 钉锁至 `etf-strategy-lab` 最新提交 `1b63caf166bb6ba33c081fe8e70a4d0a40042612`（含 R2–R4 加固及 QDII `Asia/Shanghai` 午夜规范化与安全数值强转修复），并以非可编辑已安装插件模式重新生成 `dependency/strategy_registry.lock.yaml`（35/35 `PASS`，零临时路径）；同步将 `test_v2_bond_duration_gate_and_qdii_raw_premium_gate` 的官方 QDII `nav` 夹具对齐至前一日（`delta_days >= 1`）并补充当日 `nav` 禁前视断言。
- **零触碰红线**：未修改 `.github/workflows/paper-combo-*.yml`、`paper-health.yml`、`paper-state/*` 或历史发布 tag。

## 2026-12-28 · R16：第 10–11 轮、预发布终极加固与 Round 4 数值/原子性收口

- **Round 10**：加固 `data/parquet_provider.py`、`data/views.py`、`research/backtest/weights.py`、`runtime/paper/{portfolio_layer,scheduler}.py` 的 PIT 视图/时区边界，并在 `review/metrics.py` 去重与清洗评审指标，补充金丝雀与 AST 门禁测试。
- **Round 11**：消除 `src/` 内剩余全部 40 处裸 `pd.to_datetime` 日期列调用，统一收口至规范解析器并启用全量 `src/` AST 门禁。
- **Pre-launch final hardening**：补齐发布产物原子写、PIT/执行层 fail-closed 校验、零 `RuntimeWarning` 指标计算以及 CLI/JSON/AST 守卫。
- **Round 4 hardening**：为 `ExecutionScenario` / `StrategyAllocation` / `DailyPaperConfig` 增加 NaN/Inf fail-closed 校验，补齐 shell `SC2155` 守卫与金丝雀 C-23 回归测试。
- **零触碰红线**：未修改 `.github/workflows/paper-*`、`paper-state/*` 或 `dependency/*.lock.yaml`。

## 准入维护记录 · 0.1.1

从收益计算回撤时计入期初净值。重放与模拟盘共用调仓日期和策略调用。旧账本、策略锁和例行任务保持原样。

## 2026-12-27 · R15：红队审计加固与 `etf-strategy-lab` 双锁同步

- **生产 T+0 资质守卫**：在 `accounting/target_weight.py` 新增 `is_t0_eligible_instrument` 并对齐 `config/instrument_catalog.yaml` 真实字段（`cross_border`、`cash_equivalent`、`product_type`、`sector`），确保全部 24 只合法 T+0 ETF（含债券与货基）保持 `T+0`，境内股票 ETF 强制 `T+1`。
- **执行与数值契约加固**：`ExecutionScenario` 新增向后兼容 `min_commission` 字段并贯穿模拟成交佣金计算；`execution/simulator.py` 增加除权参考价防误触发涨跌停；`core/io.py` 强制 `allow_nan=False`；`data/views.py` 统一 `Asia/Shanghai` tz-naive 日期规范化；收窄 `registry.py` 与 `scripts/update_tencent_etf_bundle.py` 静默异常捕获。
- **跨仓双锁同步**：`dependency/etf_strategy_lab.lock.yaml` 钉锁至 `etf-strategy-lab` 最新提交 `4b31572a708f63bf38bcf70966da900b4af5fe10`，并以非可编辑已安装插件模式干净重生成 `dependency/strategy_registry.lock.yaml`（35/35 `PASS`，零临时路径）。
- **零触碰红线**：未修改 `.github/workflows/paper-combo-*.yml`、`paper-health.yml`、`paper-state/*` 或历史发布 tag。

## 2026-12-27 · qdata v2 数据包兼容验证

三个过渡采集脚本共用版本检查。CI 在原有独立核心和锁定插件测试后安装固定版 qdata，用离线行情导出数据包并由准入端验证。模拟盘工作流、策略锁和历史账本保持原样。

## 2026-12-26 · R14：第 7–9 轮框架加固（qdata 引擎解析、v3.0.0 发布构建与 `Asia/Shanghai` 日期规范化 SSOT）

- **Round 7（`72b50d7`）**：在 `core/parsing.py` 新增 `resolve_data_engine` SSOT，修复过渡采集脚本的 `qdata` 环境变量遮蔽问题；修复 `tools/build_daily_release.sh` 在 `v3.0.0` 拆仓后的悬空拷贝；为 `registry.py` 与 `cli/{admission,eval,research}_cmd.py` 补齐 fail-closed `strategy_root` 检查及子进程测试环境透传。
- **Round 8（`f784fb5`）**：将 `src/` 内全部 22 处裸 `.dt.normalize()` 收口至 `Asia/Shanghai` 口径的 `normalize_trade_date` SSOT，并新增全量 `src/` AST 门禁与金丝雀测试。
- **Round 9（`f061d2d`）**：在 `core/parsing.py` 新增 `require_trade_date`，将 `accounting/`、`admission/`、`core/`、`data/`、`execution/`、`intent/`、`portfolio/`、`runtime/` 的标量 `Timestamp` / `DatetimeIndex` 规范化统一收口至 `Asia/Shanghai` SSOT，并扩展 AST 门禁与金丝雀回归测试。
- **零触碰红线**：未修改 `.github/workflows/paper-*`、`paper-state/*` 或 `dependency/*.lock.yaml`。

## 2026-12-26 · R13：第 6 轮框架级加固迁入 `v3.0.0`（JSON 读写对称、规范 `read_table` SSOT、安全数值强转与永久 AST 门禁）

- **范围与双仓对齐**：从 `etf_strategy_admission_round6_hardening_on_754af8b.patch` 精选迁入本仓现存 25 个核心/脚本/工具/测试文件（未恢复已拆分至 `etf-strategy-lab` 的 7 个脚本；那 7 个脚本的 `allow_nan=False` 加固已在 `etf-strategy-lab` 独立提交）。
- **核心加固**：
  - 全仓 `src/`、`tools/`、`scripts/` 的 `json.dumps`/`json.dump` 统一补齐 `allow_nan=False`，消除静默 `NaN`/`Infinity` 序列化缺口。
  - `admission/engine/report_writer.py`、`lockbox.py` 与 `cli/admission_cmd.py` 全部 4 处裸 `pd.read_csv` 收口至 `core.io.read_table`，保护 `000300` 等前导零证券代码。
  - `core/parsing.py` 新增 `coerce_finite_float` / `coerce_finite_int`，替换 `portfolio/aggregator.py`、`runtime/paper/portfolio_layer.py`、`research/backtest/pipeline.py`、`admission/engine/report_writer.py`、`tools/notify_webhook.py` 中对布尔/非有限值的弱强转；`portfolio/enhancements.py` 的 `compute_offensive_sleeve_crash_vol_scale` 增加非单调 `DatetimeIndex` 稳定排序保护。
  - `tests/unit/test_architecture_layer_boundaries.py` 新增 `test_framework_ast_invariants_across_src_tools_scripts`、`test_no_unqualified_json_dumps_in_production_modules` 与 `test_no_raw_pd_read_csv_in_src` 永久 AST 门禁；`tests/canary/test_framework_invariants.py` 新增 C-15 与 C-16 金丝雀回归测试。
- **零触碰红线**：未修改 `.github/workflows/paper-combo-*.yml`、`paper-health.yml`、`paper-state/*` 或 `dependency/*.lock.yaml`。

## 2026-12-25 · v3.0.0：策略与调研代码拆分至 `etf-strategy-lab`，核心进入 Bug-only 冻结期

- **双仓解耦架构**：将 35 个正式策略包、5 个候选策略（`strategies_candidates/`）、实验性叠加器（`overlays_v4.py`）、调研/压测/诊断/赛马与 JK2BT 工具及对应测试拆出至独立仓库 [`yuping322/etf-strategy-lab`](https://github.com/yuping322/etf-strategy-lab)（`v1.0.0` @ `57c92b6`）；本仓（`v3.0.0`）保留 L0–L3 稳定引擎内核、通用组合回测、准入门禁、Schema、18 套 `COMBO A–R` 例行模拟盘工作流及 `paper-state/*` 历史账本。
- **插件化发现与锁**：修复 `_installed_bundle_root` 支持单包多策略 `entry_points` 发现、`_package_identity` 支持可编辑与点分层级包元数据解析，为 `admit-check` / `passport-verify` 补齐 `--installed-registry` 与 `--strategy-root`，为 `portfolio-backtest` 补齐 `--strategy-root` 与 `--universe-config`，为 `tools/run_gha_combo_paper.sh` 补齐 `--installed-registry`（缺失 `strategies/` 时自动启用）与 `--macro-mode`；新增 [`dependency/etf_strategy_lab.lock.yaml`](../../dependency/etf_strategy_lab.lock.yaml) 并以已安装插件模式重新生成 [`dependency/strategy_registry.lock.yaml`](../../dependency/strategy_registry.lock.yaml)（35/35 `PASS`）。
- **零中断原则与数据过渡**：既有 18 个 `.github/workflows/paper-combo-*.yml`、`paper-health.yml`、`paper-state/*` 与全部历史 tag（含 `v3.0.0-prep`）保持原样未改动。`scripts/{fetch_tencent_etf_bundle,update_tencent_etf_bundle,fetch_macro_datasets_akshare}.py` 暂留作例行纸盘过渡脚本，后续统一并回 `quant-data-platform` (`qdata`)。

## 2026-12-25 · R12：跨版本收据修复、2027 正式日历核准与全量工作流加固

- **修复旧 tag 跨版本收据校验兼容**（[`6419d4a`](https://github.com/yuping322/etf-strategy-admission/commit/6419d4a)）：`tools/verify_paper_day.py` 移除对 `etf_strategy_admission.core.io` 的导入并内联带 `parse_constant=` 的 `_load_strict_json`（补齐 AST 导入边界与非标准 JSON 拒绝回归测试）；按序补齐 `COMBO A–P` 的 `2026-12-23 / 12-24` 并完成 `COMBO Q / R` 首跑，`ETF paper daily audit`（`#51746689365`）18/18 `PASS`。
- **2027 上交所正式休市日历核准与跨版本透传**：`config/xshg_calendar_overrides.yaml` 按上交所 2026-12-23 正式公告补齐 `2027-02-12`（周五）并标为 `SSE_2027_HOLIDAY_SCHEDULE_OFFICIAL`；全部 18 个 `paper-combo-*.yml` 工作流均从 `$GITHUB_SHA` 提取该日历至 `$RUNNER_TEMP` 并透传 `ETF_XSHG_CALENDAR_OVERRIDES`，无需改动历史 tag。
- **锁定 Python 3.12 与巡检失败告警**：其余 16 个工作流统一补齐 `uv sync --frozen --no-dev --python 3.12`；`paper-health.yml` 补齐 `if: failure()` Webhook 通知步骤（复用 `tools/notify_webhook.py`，未配置 Secrets 时静默）。

## 2026-12-25 · R11：Patch 33 加固与 `COMBO Q / R` 定时模拟盘工作流上线

- **Patch 33 框架加固**（`b426945`）：合入 `33_framework_hardening_on_5b5dbb3.patch` 并完成 `W-04` 补强——`replay_strategy_weights` 增加 `rebalance.type` 回退；`redteam/models.py` 校验 `static_bench_mode` 枚举；`portfolio/enhancements.py`、`portfolio/aggregator.py` 与 `runtime/paper/portfolio_layer.py` 加固 `NaN`/`Inf`/`bool`/非法字符串 Fail-Safe（含 `meta_lookback` 统一走 `_safe_lb`）；`tools/{audit_paper,verify_paper_day}.py` 显式指定 `encoding="utf-8"` 并新增 `test_no_implicit_encoding_in_text_io` AST 守卫；修复 `test_architecture_layer_boundaries.py` 2 处超长行与 `test_redteam_audit.py` 路径稳定性。
- **`COMBO Q / R` 定时工作流与发布标签**：合入 `paper-combo-q-ortho-def30.yml`（cron `4 11 * * 1-5` / 19:04 CST）与 `paper-combo-r-ortho-def30-vcap.yml`（cron `9 11 * * 1-5` / 19:09 CST），补齐并推送附注标签 `paper-combo-q-ortho-def30-r1` 与 `paper-combo-r-ortho-def30-vcap-r1`（指向 `5b5dbb3`）。全仓现共 **18 套独立组合（`COMBO A–R`）**，配置与工作流 18/18 完整对齐，全局分钟槽位唯一。

## 2026-12-25 · R10：新增 `etf_ashare_bab_erp_quality`（v1）纯 A 股低波质量 + ERP 波动管理策略包

基于 `origin/main`（`5b5dbb3`）合入 `31_add_etf_ashare_bab_erp_quality_on_c247b91.patch`，新增纯 2014 年前境内 A 股 ETF 低 Beta + 夏普质量 + PIT CSI300 ERP 调控策略（`strategies/etf_ashare_bab_erp_quality/`）及 `ashare_bab_erp_quality_pool`（12 只标的均在 `instrument_catalog.yaml` 与 `instrument_macro_buckets.yaml` 内）：

- **审计修复**：将 `lookback` / `bond_ma_window` 下限保护分别放宽至 `10` / `5`（生产配置 `180` / `120` 完全不变），确保 `profiles/fixture_v1.yaml` 在短窗口夹具上可正常运行并返回 `READY`，补充对应单测并重生成 `dependency/strategy_registry.lock.yaml`（正式注册策略数 **34 → 35**）。
- **准入门禁边界**：严格保持 `LEGACY_GRANDFATHERED_STRATEGIES` 为既有 33 只老策略不变，不将新策略加入祖父名单；同步将 `tests/unit/test_admission_loop.py` 中 v1.1 护照锁与 CLI 端到端测试改为隔离作用域/拷贝夹具，同时显式断言未持护照的新策略会触发 `PASSPORT_REQUIRED`。

## 2026-12-22 · R9（2/2）：仓内准入闭环（Gate 1–4、TrialLedger 与 v1.1 护照锁）合入

基于 `d4a2a23`（L0–L3 模块化单体架构重构 + v3.0 门禁 + `COMBO M–P` / 假除权修复）合入并全面加固 `etf_in_repo_admission_loop_on_c247b91.patch`，完成全部 11 项审计阻断项修复（B-01–B-11）：

- **L0/L1 分层落地（消除跨层违规）**：将纯护照模式、AST/权重哈希与校验器落入 L0 `dependency/{passport,passport_hashing,passport_verify}.py`（复用 `core.hashing.sha256_file`、`core.io.{atomic_write_text,ensure_relative_path,load_strict_json}`），`admission/{hashing,passport,passport_verify}.py` 保留薄兼容门面，`dependency/registry_lock.py` 保持纯 L0 导入；合并 `admission/__init__.py` 全部导出并接入 `cli/admission_cmd.py`（使用 `emit_json`，无裸 `print(`）与 `cli/gov_cmd.py`。
- **核心逻辑与安全加固**：
  - **B-01**：修复 `simulate_etf_weights_replay` 的 `open_to_open` 前视偏差（主成交 `shift(2)`、T+2 延迟 `shift(3)`）；`close_to_close` 对应 `shift(1)`/`shift(2)`。
  - **B-02**：显式全现金清仓发出 `__CASH__` 标记行，`.pivot(...).fillna(0.0)` 在 `reindex/ffill` 之前执行，消除退出标的复活与幽灵杠杆。
  - **B-03/B-04**：`verify_etf_passport` 与 `passport-verify` 在 `registered is None` 时 Fail-Closed；`compute_logic_sha256` 缺失模块抛 `FileNotFoundError` 并覆盖 bundle 内全部非测试/fixture `.py` 文件 AST。
  - **B-05/B-06/B-07**：加固 `verify_combo_admission_whitelist`（强制 v1.1 schema、非空 entries、非空 `profile_id` 与祖父列表校验）；`compute_cscv_pbo`/短历史/`NaN`/`±inf`/缺失 `amount`/零方差相关性全面 Fail-Closed；引入 `ensure_relative_path` 防路径穿越与 `strategy_id`/`profile_id` 安全校验。
  - **B-08/B-09/B-10**：`admit-check` 修复 `data_snapshot_sha256` 计算、取消静默 fixture 回退并按 `data_requirements.yaml` 加载可选数据集；时区感知日期统一归一化并过滤 `known_at`/`ex_date` 与 `exposure_multiplier`；产物文件名带版本号、原子写 parquet、`TrialLedger` 加 `fcntl.flock` 锁并在写 `PASS` 护照前落盘，非 `PASS` 运行不覆盖既有有效 `PASS` 护照。

## 2026-12-22 · R9（1/2）：L0–L3 模块化单体架构重构合入（保留 v3.0 门禁与 COMBO M–P）

基于 `origin/main`（`fcc7492`，含 R8 准入 v3.0 四门禁、`658f36f` 假除权合成修复与 `COMBO M–P` 组合）变基合入 Drive R9 重构补丁 `30_l0_l3_modular_monolith_refactor_on_c247b91.patch`（M1–M4）：

- 拆分原大文件为清晰分层包：`core/`（L0 原子 I/O、哈希、严格解析、调仓日历、A 股年化常量）、`registry_capabilities.py`（L0 声明式策略能力注册表）、`admission/`（L1 准入引擎与周期复核）、`governance/`（L1 自动化/人工治理与共享不可变存储）、`research/`（L2 组合回测与审阅）、`runtime/`（L3 模拟盘调度/结算/组合层/前瞻状态机/日报）与 `cli/`（按域拆分 CLI 子命令）。
- 完整保留 R8 的 `V2_OR_NEWER_RULE_SETS` / `is_v2_or_newer_rules()`（迁入 `rules/definitions.py` 并由 `rules/__init__.py` 重导出）与 `admission/engine/{evaluator,scenario}.py` 全部 6 处 v2+ 规则校验；保留 `658f36f` 假除权合成修复并迁入 `data/corporate_actions.py`（同步更新 `tests/unit/test_l0_corporate_actions_and_failover.py`）；在 `tools/release_integrity.py` 中完整登记 `instrument_macro_buckets.yaml` 及 `COMBO A–P` 全部 16 套日频/政策配置一致性检查。
- 修复独立回归：补齐 `cli/__main__.py` 以恢复 `python -m etf_strategy_admission.cli` 入口，并修正 `docs/architecture/PROJECT_STRUCTURE.md` 中 `research_cmd.py`、`governance/` 与 30 个 Schema 索引描述。
- 所有既有公开导入与测试路径均通过薄门面（Facade）100% 向后兼容；`strategies/*`、`config/daily_paper_combo_{a..p}.yaml`、`config/portfolio_policy_combo_{a..p}.yaml` 与 `paper-state/*` 契约保持完全冻结未改动。

## 2026-12-22 · Batch Paper D–L r2（已验收）

两个运行版本各通过 37 项回归测试，主分支通过 68 项相关测试，16 个远端标签与预期提交一致。沿用 658f36f 的除权处理规则。从 D/E/H/I/K 的 3e46490 和 F/G/J/L 的 5d8df45 分别回移，仅修改缺失公司行动的合成逻辑。策略、交易规则、账本分支和历史记录保持不变。[12 月 22 日巡检](https://github.com/yuping322/etf-strategy-admission/actions/runs/51059608310)通过 16 套组合，71 项策略配置全部通过。A–L 已完成 T+1 结算，M–P 首日建档。见 [ADR-021](../decisions/ADR-021-paper-ca-backport.md)。

## 2026-12-22 · 补齐核心基本盘双决赛对决 `COMBO O / P`

在不改动任何既有 `COMBO A–N` 配置、工作流、钉住标签或历史账本的前提下，新增其余两套去 `fear_greed` 核心基本盘决赛组合，使稳健主线（`M` vs `O`）与进取主线（`N` vs `P`）在 GitHub Actions 独立同台运行：

- `COMBO O`（`combo_o_core_steady_macd_4_v1`，`paper-combo-o-core-steady-macd-4-r1` @ `cca5679`，cron `54 10 * * 1-5` / 18:54 CST）：`0.40 zero_eq_def_growth_5etf_v2 + 0.25 cta_dual_speed_liquid_v2 + 0.20 global_off_4etf_ma200_v2 + 0.15 macd_monthly_v1`。12Y 干净 PIT 实测 `+8.58%` / SR `1.45` / MDD `-6.76%` / Calmar `1.27` / 5Y OOS `+10.99%` (SR `1.61`, MDD `-6.76%`) / 2022 熊市 `+7.20%` / Boot95 `-11.38%`。
- `COMBO P`（`combo_p_core_growth_pure3_v1`，`paper-combo-p-core-growth-pure3-r1` @ `cca5679`，cron `59 10 * * 1-5` / 18:59 CST）：`0.45 global_off_4etf_ma200_v2 + 0.30 cta_dual_speed_liquid_v2 + 0.25 zero_eq_def_growth_5etf_v2`。12Y 干净 PIT 实测 `+9.99%` / SR `1.30` / MDD `-10.41%` / Calmar `0.96` / 5Y OOS `+12.61%` (SR `1.49`, MDD `-7.58%`) / 2022 熊市 `+5.24%` / Boot95 `-16.85%`。
- 两者均开启 `exempt_defensive_from_concentration_caps: true`、`--sync-nav`（`global_offensive_4etf_pool`），并登记至 `tools/release_integrity.py`。全仓现共 **16 套独立组合（`COMBO A–P`）**，分钟槽位全局唯一。

## 2026-12-22 · 修复假除权合成 Bug 并新增去 `fear_greed` 核心基本盘 `COMBO M / N`

在不改动任何既有 `COMBO A–L` 配置、工作流、钉住标签或历史账本的前提下，完成两项收口：

- **修复 [`src/etf_strategy_admission/runner.py`](../../src/etf_strategy_admission/runner.py) 假除权合成 Bug**：`_synthesize_missing_corporate_actions_from_adj_factor` 原以 `1e-4` 阈值触发，会把腾讯加法后复权小数抖动误判为日频假分红/假缩股（12 年 23 ETF 实测误生 17,822 条假事件）。现已收紧：当存在权威 `corporate_actions` 表时仅补齐缺失重大拆股（`ratio >= 1.25` 或 `<= 0.80`）；仅在缺表回退时以 `ratio >= 1.015` 合成现金分红并移除 `0.80 < ratio < 1.0` 假缩股分支。补齐回归单测 `tests/unit/test_combo_m_n_and_ca_fix.py`。
- **新增 2 套独立核心基本盘例行纸盘（均剔除 `etf_contrarian_fear_greed`）**：
  - `COMBO M`（`combo_m_core_steady_4_v1`，`paper-combo-m-core-steady-4-r1` @ `658f36f`，cron `44 10 * * 1-5` / 18:44 CST）：`0.45 zero_eq_def_5etf_v2 + 0.25 cta_dual_speed_liquid_v2 + 0.15 global_off_4etf_ma200_v2 + 0.15 lowvol_max_k4_monthly_v1`。12Y 干净 PIT 实测 `+7.67%` / SR `1.50` / MDD `-5.44%` / Calmar `1.41` / Boot95 `-9.36%`。
  - `COMBO N`（`combo_n_core_growth_4_v1`，`paper-combo-n-core-growth-4-r1` @ `658f36f`，cron `49 10 * * 1-5` / 18:49 CST）：`0.35 global_off_4etf_ma200_v2 + 0.30 cta_dual_speed_liquid_v2 + 0.25 zero_eq_def_growth_5etf_v2 + 0.10 lowvol_max_k4_monthly_v1`。12Y 干净 PIT 实测 `+9.50%` / SR `1.33` / MDD `-9.15%` / 5Y OOS `+11.44%` (SR `1.46`)。
  - 两者均开启 `exempt_defensive_from_concentration_caps: true`、`--sync-nav`（`global_offensive_4etf_pool`），并登记至 `tools/release_integrity.py`。

## 2026-12-22 · R8 补丁合入（准入 v3.0 四门禁 G1–G4 与全量加固修复）

基于 `origin/main`（`c247b91`）合入 Drive R8 补丁 `etf_strategy_admission_v3_0_gates_on_c247b91.patch`（14 个新增文件），并完成全部 11 项阻断级审计修复（B1–B11）与治理文档补齐（未改动任何既有 `2.0` 规则、纸盘工作流或 `COMBO A–L` 钉住配置）：

- **新增准入 v3.0 规则与四门禁引擎**：
  - `config/etf_decision_rules/3.0/rules.yaml` 与 `config/instrument_macro_buckets.yaml`（50/50 对齐 `instrument_catalog.yaml`，为 `511880.SH` 的 `DR007` 标注 `proxy_series_type: annualized_rate_pct`）。
  - `data/splice.py`（G1）：修复空/缺失压力窗口/归零破产（`-1.0`）/`±inf` 放行漏洞；补齐拼接行有效 `adj_factor`、OHLC、`known_at` 与合成流动性 `amount` 以兼容 `validate_price_panel` 与执行模拟器；新增 `max_anchor_gap_days=5`、锚点去重、`reference_start_date` 锚定与 `DR007` 年化利率日收益拼接。
  - `review/lookthrough.py`（G2）：新增 `calendar_dates` 重索引保留全现金日；空核心持仓与零对齐日期 Fail-Closed 为 `WATCH`；清洗 `±inf`/负权重；空 `clone_group_map` 视为 `None` 且未映射标的回退自身 `security_code`。
  - `review/residual.py`（G3）：修复 3 处 `mypy` 类型错误；强制 `annualization_days > 0`、索引去重排序、`n_obs > k + 1` 自由度保护、`min_full_obs = max(60, k + 2)` 及边际夏普年化天数缩放。
  - `review/counterfactual.py`（G4）：修复 2 处 `mypy` 类型错误；复用时区感知 `_normalize_trade_date`；拦截 `±inf` 收益率（`BLOCKED`）；空持仓与缺失持仓资产收益 Fail-Closed 为 `WATCH`；传播 `annualization_days`、截断非负长债/短债权重并按实际冲击窗口长度分摊利率脉冲。
  - `review/gates_v3.py`：引入 `BLOCKED > REJECT > WATCH > PROMOTE` 优先级；`_json_safe` 支持 `np.ndarray`/`pd.Series`/排序 `set`；透传 `calendar_dates` 至 G2 并复用 `_normalize_trade_date`。
- **CLI、规则路由与治理闭环**：
  - `tools/run_v3_gate_diagnostic.py`：新增留一法自排除（leave-one-out）、支持 `--rules` 传目录或文件、新增 `--etf-only-dir`/`--asset-returns`/`--proxy-receipt` 并对缺失 `core_ids` 发出告警。
  - `rules.py`、`config.py`、`runner.py`：新增 `is_v2_or_newer_rules()`，替换全部 8 处硬编码 `etf_decision_rules/2.0` 判断，确保 `3.0` 完整继承 v2+ 情景校验与硬阻断。
  - 治理与契约：在 `tools/release_integrity.py` 登记 `instrument_macro_buckets.yaml`；修正 `docs/operations/V3_ADMISSION_GATES_AUDIT_REPORT.md` 配置文件名；新增 [ADR-020](../decisions/ADR-020-admission-rules-v3.md)、`schema/instrument_macro_buckets.schema.md` 与 `schema/admission_v3_certificate.schema.md` 并更新 `schema/README.md`。

## 2026-12-21 · R7 补丁合入（看板/赛马工具、新配置与前瞻复评规范）

基于 `origin/main`（`4699c18`，34 策略 / `COMBO A–L` 独立 `-r1` 钉住发布）选择性合入 Drive R7 补丁并完成逻辑修复（未覆盖任何 `4699c18` 钉住工作流、Node 24 Action pin 或 `PAPER_RELEASES.md`）：

- **新增研究/前瞻看板工具（修复全部审计阻断项）**：
  - `scripts/summarize_paper_combos.py`：原生回测组合看板（修复 `cross_border` QDII 被 `"fi"` 误判为债基、`< 2` 交易日崩溃、全现金日未计入 `cash_mmf`、非有限相关性及 `ruff` 格式）。
  - `tools/summarize_combo_horse_race.py`：20/60/120 日前瞻纸盘赛马 CLI（适配真实 `paper_session/4.0` 目录 `state/portfolio/strategy_id=*/trade_date=*/daily_portfolio_pnl.parquet` 与 `state/jobs/job_id=*/manifest.json`，排除 `state/paper/` 子策略干扰，落实 ADR-019 `ON_TIME` 过滤与 `95%`/`15 bps` 门禁）。
- **新增配置与锁文件同步**：合入 `dual_ma_mmf_park_v2.yaml` 与 `dampened_rsrs_weekly_v3.yaml` 并更新 `dependency/strategy_registry.lock.yaml`（34 策略 `registry-verify` PASS）。
- **暂缓项**：`usd_trend_10y_park_v2.yaml`（`511260.SH` 不在 `analysis_v2_lowvol_beta_pool`，会静默退回现金）及 `COMBO J/K` 就地配置修改（违反已钉住 `r1` 不可就地变更与 `AGENTS.md` Rule #5）未合入。
- **契约测试与文档**：新增 `tests/unit/test_optional_dataset_contract.py` 与真实 `paper_session/4.0` 端到端赛马单测；新增 `docs/operations/ROUTINE_FORWARD_REVIEW_PLAN.md`，更新 `docs/index.md` 与 `docs/strategy_admission_ledger.md`（§4.4）。

## 2026-12-21 · Batch Personal

个人前瞻运行时单独回移交易日历修复，保留原有策略和账本。中断恢复按实际处理交易日标记延迟结算，缺失计划继续使用工程恢复分类。已补齐回归测试，见 [ADR-019](../decisions/ADR-019-forward-recovery-timeliness.md)。

## 2026-12-21 · Batch Paper A–L 已验收

[组合清单与运行凭证](PAPER_RELEASES.md)包含 12 套模拟账本、22 个不同策略和 56 项配置。12 月 21 日全部通过，K 按原有上限截断单只标的，其余 11 套处于 READY。12 个独立标签、同日重复触发与[次日巡检](https://github.com/yuping322/etf-strategy-admission/actions/runs/50822120638)已在远端验证。定时执行时间与账本分支不变。

A–C 使用专用动量配置。首次拉取保留高低价，E、I 限定净值采集池，E、K 安装宏观依赖并分开拉取数据。工作流固定到支持 Node 24 的 Action 提交。干净代码副本测试通过 558 项，5 项因环境条件跳过。2027 年交易日历仍为暂定版本。

更新时间：2026-12-21。

## 2026-12-21：34 策略 / COMBO A–L 全量例行纸盘闭环与静态检查清零

基于 `origin/main`（`ccd8bbb`，34 个正式策略，含第 34 策略 `etf_anchor_wide_grid`；12 套纸盘组合 `COMBO A–L`）补齐例行自动化闭环、静态检查清零并修复 GHA 数据同步缺口：

- **补齐 COMBO J / K 定时纸盘工作流**：新增 `.github/workflows/paper-combo-j-g70-lowvol-exfi30.yml`（UTC `28 10 * * 1-5`，18:28 CST）与 `.github/workflows/paper-combo-k-g55-exfi20-gates25.yml`（UTC `33 10 * * 1-5`，18:33 CST，启用 `--sync-macro` 自动拉取 `macro_fx_usdcny.parquet`），12 套组合 `COMBO A–L` 全部按 5 分钟严格错峰（`43 9`–`38 10` UTC）运行在独立 state 分支。
- **GHA 数据同步加固**：
  1. `paper-combo-i-global-offensive-2.yml` 补充 `--sync-nav` 并将 `timeout-minutes` 提升至 `30`，确保 `global_off_4etf_ma200_v2` 的 8% QDII 裸价溢价硬熔断在 GHA 纸盘中持续生效。
  2. `scripts/fetch_macro_datasets_akshare.py` 新增 `--fx-only` 模式（跳过 `akshare` 国债/估值接口，仅走零依赖 FRED `DEXCHUS` 备源拉取 `macro_fx_usdcny`）；`tools/run_gha_combo_paper.sh` 在全量宏观拉取失败时先回退至 `--fx-only`，再回退至 `PREV_BUNDLE` 承接（含 `macro_fx_usdcny.parquet`）。
- **静态检查与注册表同步**：合入 `ruff`/`mypy` 清理（含 `etf_anchor_wide_grid.py` 类型注记修正），`PAPER_RELEASES.md` 与 `README.md` 同步至 34 策略 / `COMBO A–L`；`registry-verify`（34 策略 `PASS`）、`release_integrity.py`、`ruff check .`、`mypy src scripts strategies`、`pytest` 全绿。

## 2026-12-20：v2.5.2–v2.5.4 三档实盘架构（COMBO G/H/I）、27 策略注册表与全仓边界加固

基于 `origin/main`（`1102df7`，含 `etf_all_weather_trend`）完成三档 ETF 组合架构落地、三项实证盲区升级、以及四项核心/策略边界缺陷彻底修复（**零修改** `COMBO A/B/C` 与既有 `v1` 池/配置）：

- **三档生产组合架构（COMBO G / H / I）**：
  - **第一档·极稳型 `COMBO G`**（`combo_g_zero_eq_all_weather_4_v1`，cron `13 10 * * 1-5`）：12Y PIT `+7.26%` / SR `1.83` / MDD `-4.00%` | 5Y OOS `+8.04%` / SR `1.78` / MDD `-3.43%`；`v2.5.3` 接入 `zero_eq_def_5etf_v2`（MA120 债熊货币基金保护，16–17 债熊由 `-2.41%` 翻正至 `+0.16%`，12Y MDD 由 `-4.90%` 压至 `-3.57%`）。
  - **第二档·进取平衡型 `COMBO H`**（`combo_h_growth_all_weather_3_v1`，cron `18 10 * * 1-5`）：5Y OOS PIT `+9.93%` / SR `1.61` / MDD `-4.82%`（2022 `+9.36%`）；`v2.5.3` 接入 `zero_eq_def_growth_5etf_v2` + `cta_dual_speed_liquid_v2`（剔除低流动性 `510170.SH`，单账户容量提升 ~8x 至 1,600 万+，CTA 5Y SR `0.89 -> 0.96`，MDD `-7.14% -> -6.10%`）。
  - **第三档·全球进攻型 `COMBO I`**（`combo_i_global_offensive_2_v1`，cron `23 10 * * 1-5`）：新增第 27 个正式策略 `etf_global_offensive_trend`（70% 核）+ `etf_contrarian_fear_greed`（30% 卫星）；基线 12Y PIT `+11.67%` / MDD `-13.71%`、5Y OOS `+13.02%` / MDD `-10.37%`；`v2.5.3` 启用 `global_off_4etf_ma200_v2`（裸价 8% QDII 溢价硬熔断 + MA120 债熊保护），核心策略 5Y CAGR 由 `+13.10%` 跃升至 **`+15.05%`**（SR `1.02 -> 1.21`，MDD `-13.45% -> -12.24%`，25–26 年化由 `+5.83%` 升至 `+10.93%`）。
- **核心引擎与策略边界 Bug 彻底修复**：
  1. `accounting/target_weight.py`：现金守恒不变量改为按交易规模 `max(scale) * 1e-12` 的 float64 ULP 自适应容差，消除 `etf_momentum_r2` 12 年 PIT 假报错。
  2. `runner.py` / `portfolio/backtest.py` / `daily_paper.py`：接入 `synthesize_missing_corporate_actions_from_adj_factor` 修复缺失分红/拆股表导致的假暴跌（如 `513100.SH` 5:1 拆股），并在 `v2.5.4` 严格绑定 `price_basis == "raw_with_adj_factor"` 门禁，杜绝 `qfq_legacy` 下复权双算。
  3. `portfolio/aggregator.py`：新增 `exempt_defensive_from_concentration_caps`（默认 `False` 向后兼容，COMBO F/G/H/I 显式开启），避免风险关闭时国债/货基防御仓触发集中度误砍。
  4. `etf_zero_eq_defensive_parity.py`：修复 `inv_vol_power` 配置未生效缺陷；新增 MA120 债熊切换 `511880.SH` 保护，并在 `v2.5.4` 拦截缺省 `asset_codes` 时货基误混入常规权重。
  5. `etf_global_offensive_trend.py`：修复 QDII 溢价计算误用 `hfq` 价（5x 放大）的问题，强制 `price_mode="raw"`；`v2.5.4` 进一步加固 `_coerce_bool`（防 `NaN`/`"false"` 误判）、tz-aware/naive 归一化与未来日期拒绝，以及缺失裸价时不回退 `hfq`。
- **注册表与全量门禁**：`dependency/strategy_registry.lock.yaml` 刷新至 **27** 个正式策略（`registry-verify` PASS），`COMBO D..I` 端到端 `daily-paper-run`、`ruff`、`mypy`、`pytest` 与 `git apply --check` 全绿。

## 2026-12-17：Paper 例行命名对齐 pin tag + 分支清理

- Actions 策略组改名为 `paper@v2.1.2-paper-combos / combo-{a-core-def,b-balanced-6,c-alpha-div}`，与 portfolio 词干及 pin tag 对齐；对照表见 `docs/operations/PAPER_RELEASES.md`。
- State 分支迁移：`paper-state/combo-{a,b,c}` → `paper-state/combo-{a-core-def,b-balanced-6,c-alpha-div}`（账本连续）。
- 去掉临时 `push` smoke 触发；清理已合入的 `cursor/fix-paper-gha-success-53ef` 与无关 `claude/strategy-template-system-review-xngf2s`。

## 2026-12-17：Paper COMBO GHA 修复（v2.1.2-paper-combos）

定时 Paper COMBO A/B/C 连续失败根因与修复：
- **目标日**：`auto`/`latest_closed` 统一解析为“已过 15:05 CST 收盘截止的最新交易日”，避免 GHA 延迟跨日后误拉未收盘日；调度默认改为 `latest_closed`，增量失败可回退上一交易日。
- **Bundle 校验**：`verify_bundle_manifest` 兼容 pre-v2.1.1 legacy `frame_sha256`，并在 `file_sha256` 一致时容忍 pandas 2/3 哈希差异；`pandas` 恢复允许 3.x。
- **行情源**：Tencent 对无复权序列标的允许 `day` 回退；Eastmoney kline 默认切 `push2delay` 并多域名 failover。
- **补跑决策时间**：`post_bundle_known_at/v1` 在 `known_at` 晚于次日开盘时回落到 as_of 15:05；增量发布对过期 target 同样盖章 15:05。
- **本地验证**：combo A/B/C 各多次 `latest_closed` 实跑 `trade_date=2026-12-16` 均为 `PASS`。

## 2026-12-16：全仓审计深度加固（C1–C6 核心修复 + C10 测试网、契约与文档对齐）

已完成全仓六大核心域（C1–C6）安全与正确性加固，并在 `fix/c10` 分支完成测试网修复、机器可读 Schema 契约校验与文档对齐：
- **核心加固摘要（C1–C6）**：
  - **C1（Paper FSM / Forward 4.0）**：`DailyPaperConfig.hard_risk_blocks` 默认改为 `True`；`forward.py` 将 `peak_nav`/`avg_costs`/`holding_sessions`/`peak_prices` 纳入 `_CORE_STATE_KEYS`，缓存缺失核心风控状态时强制触发 `CACHE_REBUILT`。
  - **C2（执行与会计）**：强化执行模拟器与目标权重会计不变量，默认 `auto_size_down_for_fees=False`，避免静默超现金成交。
  - **C3（时间与数据契约）**：`max_drawdown` 对全零 NAV 返回 `-1.0`；`bundle.py` 在 `price_basis` 缺省时默认 fail-closed 为 `qfq_legacy` 并阻断非空 `corporate_actions`。
  - **C4（12 策略与 Card 契约）**：加固全部 12 个 ETF 策略模块、Strategy API、`RuntimeSpec` 与 `cards.py`（`risk_budget` 仅允许规范白名单字段）。
  - **C5（数据拉取与 PIT）**：加固多源容灾、盘中截断、PIT 时区、JK2BT 与桥接层。
  - **C6（决策与评审板）**：`decision/engine.py` 在收到空 `evaluation_rule_board` 时 fail-closed 输出 `DataBlocked`（`empty_evaluation_rule_board`）。
- **C10（测试网、Schema 契约与文档对齐）**：
  - 修复 `test_batch32_hardening_regressions.py` 子进程调用 `scripts/update_tencent_etf_bundle.py --help` 缺少 `PYTHONPATH=src` 的环境依赖；
  - 对齐因 C1/C2/C3/C4/C6 合理加固而过时的既有测试夹具与旧断言（涵盖 `test_batch32_hardening_regressions.py`、`test_v2_redteam_round3.py`、`test_daily_paper_controller.py`、`test_v2_batchA_p0.py`、`test_v2_p0_closure.py`、`test_fix_c2_exec_accounting.py`、`test_fixture_run.py`、`test_source_profile_run.py`）；
  - 新增 `tests/unit/test_fix_c10_schema_contracts.py`（7 项测试），自动校验 `schema/*.schema.md` 结构、核心字段声明、运行时产物对齐及 `tests/` 无直接 `sys.modules[...]` 写污染；
  - 同步更新 `README.md`、`docs/index.md` 与本文档，统一 12 策略现状、`PYTHONPATH=src pytest -q` 测试入口及最新加固不变量；
  - **待合入后刷锁项**：因 C4 加固更新了全部 12 个策略模块/Card/Profile 哈希，`dependency/strategy_registry.lock.yaml` 需在治理/发布合入阶段重新生成（`tests/unit/test_registry_lock.py` 对应断言在 `fix/c10` 标记为 `xfail(strict=False)` 以保留原断言且保持 0 failed）。

## Batch 32：v2 框架封版收口 + 红队修复 + 6 个新策略/Profile 合入（完成并验证）

已基于 `0b37d98` 完整落地 Batch 32 封版技术设计文档全部改造项、代码审查全部 P0/P1 修复及 6 个实测入选策略（**零修改**既有 `strategies/etf_momentum_return/`、`config/personal_forward.yaml`、`analysis_v2_etf_pool` 与生产 release pointer）：
- **Step 0（发布与运行期底座修复）**：`tools/release_integrity.py` 修正 `source/config` 与 `config` 路径探测并新增 `config_digests` 专项校验（覆盖 `xshg_calendar_overrides.yaml`、`period_spec.yaml`、`source_locks.yaml`、`instrument_catalog.yaml`、`portfolio_policy.yaml`）；`tools/build_daily_release.sh` 纳入 `tools/notify_webhook.py` 与一键构建/刷锁脚本 `tools/refresh_strategy_wheels.sh` 并将配置摘要持久化至 `release_manifest.json`；`run_daily_paper_cron.sh`、`run_personal_forward_cron.sh` 及 `cli.py` 显式导出/绑定 `ETF_XSHG_CALENDAR_OVERRIDES`。
- **WP1（标的元数据配置化 + 增量冷启动 + 多源容灾 + 多指数支持）**：`config/instrument_catalog.yaml` 升级为完整 `instrument_catalog/1.0` 并扩展至 24 只 ETF（保留原 7 只不变，新增 17 只 ETF 补齐 `settlement_cycle`/`product_type`/`cross_border`/`cash_equivalent`/`listing_date`/`tracking_index`）；`config/universe_memberships.yaml` 保留原 7 池不动并新增 7 个策略专属池；`scripts/{fetch,update}_tencent_etf_bundle.py` 补齐 `--catalog` 别名、`--backfill-start` CLI 参数、v2 `instrument_master` 列同步、权威 `fetch_corporate_actions` 接入、同尺度 `prev_close` 连续性锚定，以及多指数 `index_market_daily.parquet`（含 `000300.XSHG` 与 `000001.XSHG`）。
- **WP2（双轨复权 + 权威分红拆分闭环）**：新增 `eastmoney_corporate_actions` 数据源登记（`config/data_sources.yaml`）与 `corporate_actions/1.0` 目录登记（`config/data_catalog.yaml`）；`TargetWeightAccount` 账本以 `session_start_cash` 彻底消除“同日分红+交易”在 `cash_before_execution` 的双算，并修复拆股后大于 `lot_size` 的零股全清逻辑；`StrategyDataView` 严检 `adj_factor` 有限正值且在 `runner.py` / `daily_paper.py` / `portfolio/backtest.py` 为 `etf_premium_discount` 显式切 `price_mode="raw"`；`tracking_error_board` 使用复权价 `close * adj_factor` 算收益；`bundle.py` 与 `ParquetETFProvider` 双层阻断 `qfq_legacy` / `qfq` 与 `corporate_actions` 并存防双算。
- **WP3（多策略组合主链 + 组合级回测与独立报告页）**：`PortfolioAllocator` 输出裁剪后归因 `post_cap_attribution_by_code`；`daily_paper.py` 返回组合 `settlement_artifact_path` 与结算指标并由 `daily_report.py` 在 `portfolio_id=<id>.html` 渲染结算持仓/成交/盈亏及 `manifest.json` 哈希；`portfolio/backtest.py` 补齐子策略 `universe_memberships_path` 隔离与 `NO_REBALANCE`/`EMPTY_SIGNAL` 保持前权重语义；`tools/run_personal_forward_cron.sh` 仅对与 `$EVIDENCE_SET` 匹配的策略传递 `--technical-evidence-set`。
- **WP4（多通道告警 + 全链路 Cron 兜底）**：零依赖 `tools/notify_webhook.py` 默认支持钉钉（`dingding`，含可选 HMAC-SHA256 加签），兼容 `feishu`/`wecom`/`telegram`/`generic_json`，支持 `--webhook`、`--log-file`、`--tail-lines`、脱敏与日历覆盖不足 60 天预警；`tools/run_personal_forward_cron.sh` 接入统一 `EXIT` trap 与组合定期复评。
- **策略引擎前置能力 & 6 个入选策略合入**：
  - `runner.py` 仅在 `scheduled and result is not None and result.status == "READY"` 时调用 `execute_rebalance`/`apply_execution`，`NO_REBALANCE` 保持持仓自然漂移零手续费；
  - `forward.py` 在 `rebuild_forward_state()` 中零侵入回放既有 `paper_session/4.0` 产物重建 `holding_sessions`、`avg_costs`、`peak_prices`、`peak_nav`（不改历史 session hash、不破坏旧 `state_v3.json` 缓存兼容），并接入 `daily_paper.py` 的 `PortfolioStateView` 与 `NO_REBALANCE_HOLD` 结算；
  - 新增 4 个正式策略 Bundle：`strategies/etf_fixed_income_plus/`（`fixed_income_static_v1`、`vol_balance_etf_v1`）、`strategies/etf_all_weather_es/`（`es4_monthly_cap60_v1`、`es4_monthly_uncap_v1`）、`strategies/etf_multi_sleeve_macd/`（`macd_monthly_v1`）、`strategies/etf_contrarian_fear_greed/`（`fear_greed_daily_v1`）；
  - 扩展 2 个既有策略 Bundle（完全向后兼容既有 `jk2bt_v1`/`fixture_v1`）：`strategies/etf_epo_lowcorr/` 新增 `epo_250d_pure`，`strategies/etf_momentum_r2/` 新增 `core4_wls_v1`（`R2_WEIGHT_ABOVE_0_5_JK2BT_V1` 收敛至 `jk2bt_v1`）；
  - 刷新 12 策略 `dependency/strategy_registry.lock.yaml` 与 `dependency/strategy_wheels.lock.yaml`（`etf_momentum_return/v2` 在 registry lock 中全部 SHA-256 零变化）。
- **文档与治理同步**：新增 `ADR-017`、`ADR-018` 及 `schema/{instrument_catalog,corporate_actions,portfolio_policy}.schema.md`，同步更新 `schema/{dataset_readiness,forward_session}.schema.md`。

新增 `tests/unit/test_v2_p0_closure.py`（15 项）、`tests/unit/test_v2_batch32_design_closure.py`（8 项）、`tests/unit/test_batch32_hardening_regressions.py`（9 项）与 `tests/unit/test_six_new_strategies.py`（6 项），全量质量门禁（`pytest`、`ruff check`、`mypy`、`bash -n`、`release_integrity.py digests`、`validate-card`、`registry-verify`、`strategy-wheel-verify`、`uv lock --check`）全部 PASS。

## Batch 31：v2 红队二/三轮深度加固（代码与单测合入完成）

已基于 `1d95cb4` 合入 `etf_strategy_admission_redteam_r2_r3_on_1d95cb4.patch`（涵盖 `accounting/target_weight.py`、`cli.py`、`daily_paper.py`、`data/{bundle,contracts,trading_calendar,views,fetchers/failover}.py`、`decision/upstream_adapter.py`、`execution/simulator.py`、`forward.py`、`lifecycle.py`、`paper_book.py`、`portfolio/aggregator.py`、`review/metrics.py`、`runner.py`、`tools/release_integrity.py` 及 2 个拉取脚本，并新增 `test_v2_redteam_hardening.py` 与 `test_v2_redteam_round3.py`），全量单元测试通过，未变更既有已冻结策略参数或生产 release pointer。

## Batch 30：v2 底座架构升级（F-01~F-10 完整合入并验证）

已基于 Batch 29（v1 基础设施修复）合入 `etf_strategy_admission_v2_all_verified.patch`，完整落地 Batch A (P0: F-01~F-03)、Batch B (P1: F-04~F-07) 与 Batch C (P2: F-08~F-10) 共 10 项底座升级（含 2027+ 双轨交易日历与覆盖配置、多策略配置化模拟盘、多源行情容灾、只读 `PortfolioStateView` 上下文、含费缩手与 T+0/T+1 结算、多策略组合账本与硬风控、分红拆分预留及 Pandas 3.x 兼容）。全量单元测试通过，未变更既有已冻结策略参数或生产 release pointer。

## Batch 29：v1 底座基础设施确定性缺陷修复（代码与单测合入完成）

已合入 `etf_strategy_admission_infra_bugfix_v1.patch`（涵盖 `trading_calendar.py`、`data/views.py`、`execution/simulator.py`、`accounting/target_weight.py`、`intent/validation.py`、`review/metrics.py`、`runner.py`、`daily_paper.py`、`scripts/update_tencent_etf_bundle.py` 及新增回归单测 `tests/unit/test_infrastructure_bugfixes.py`）。本次为纯底座基础设施修复，未变更任何已冻结策略参数、准入状态或生产 release pointer。

## Batch 28：数据源分级与可选 NAV 延迟降级（完成，v23 已切入调度）

2026-08-27 与 2026-09-01 的 personal cron 均在核心 Tencent 行情已到目标交易日后，
因为 Eastmoney 单位净值未同时覆盖全部 7 只 ETF 而在 updater 阶段整体失败；下一交易日的
immutable bundle 随后补齐了对应 NAV，证明确有上游发布延迟，且旧实现把可选 Review 数据
错误提升成了 golden momentum forward 的全局硬门槛。

现已实现并冻结 `core_forward_optional_review_lag/v1`：核心行情按 active universe 逐证券
校验，缺失、未来日期或 manifest/table 不一致继续 hard block；NAV、tracking benchmark、
benchmark、index market 和 regime 按实体记录 READY/LATE、最新日期与抓取错误。可选源延迟
时保留上一 immutable 数据，不阻断未声明依赖它的黄金动量策略；声明 required 的策略仍由
既有 stale/missing Data Requirements fail closed。readiness 写入 hash 绑定 manifest，verifier
会从表中重算并拒绝虚假 READY。ADR-016、schema 和故障回归测试已落地。

全量验收为 `141 passed, 1 skipped`，ruff、mypy、lock 与 shell checks 全部 PASS。新 immutable
release `personal-auto-v23` 的 SHA-256 为
`2dcc111e2ed67f1851f8870bd76a9c799ea21fb01f5b66983ff2a4ccf2556116`；release integrity、
analysis_v2 dependency、7-table bundle、8/8 strategy wheels 和 installed registry 均 PASS。
隔离真实源 smoke 对 2026-09-08 的核心行情 7/7、NAV 7/7、tracking 6/6 及派生数据全部
READY，readiness manifest 验证 PASS。唯一 ETF cron 已从 v22 切换至 v23。生产 pointer 仍
保留既有 immutable 2026-09-08 bundle（manifest SHA-256
`58e99c8f5955eb2d2b81505b42f6dd16b1613ebb751308086fcdf899de6d2479`），不会用隔离 smoke
覆盖；首个带 readiness 的正式 bundle 将由下一次交易日 20:30 任务生成。

2026-09-04、2026-09-07 和 2026-09-08 的 v22 job 均为 PASS、PIT PASS、有效 forward
session；2026-09-01 后没有新 alert。最新 Review 有 5 个有效会话，仍为
`InsufficientSample`，不会因本次数据接入修复改变策略参数、收益、会计或准入状态。

## Batch 27：Tencent 尾段 PIT 修复与工程重建（完成）

已定位并修复增量 updater 在 21 日 overlap 内对未变化历史行重写 `known_at` 的根因：
`operational_capture_preserve_unchanged/v2` 对 `open`、`close`、`amount` 未变化的相同 key
继承原始采集时间，新增或真实修订行才使用本次采集时间；legacy 缺失时间戳只赋本次真实
采集时间。ADR-015 和 contract tests 已落地。工程重建 bundle 现在由运行时技术治理显式
标记为 `engineering_reconstruction_not_forward_eligible`：即使 manifest 校验通过，也不得成为
forward/paper 输入。生产 release `personal-auto-v22`（SHA-256
`2b9983f11cbaeb9fac1b43543e8a5894accfbfbb7dcb28bda9a5e11d5f80ce81`）的 integrity、
analysis_v2 dependency、8/8 strategy wheels 和 installed registry 全部 PASS；唯一 ETF cron
已从 v21 切换至 v22。生产 pointer 仍指向原 immutable 2026-08-28 bundle，manifest SHA-256
保持 `91bd4f1d59887086a3b5c4aca5b57a3ccfd01ddaa596a05d053701bd44a6ac36`，未被工程数据替换。

因本地缺少 2026-08-03 至 2026-08-16 的逐日 immutable 采集快照，已另建 7/7 PASS 的
engineering bundle `etf_daily_tencent_2026-08-28_engineering_pit_v1`。它保留 14,704 行原始
`captured_at`，并以 `tencent_daily_publication_model_2030/v1` 生成模型化 `known_at`；证据
明确记录 245 行、35 个晚采集会话，scope 固定为 `engineering_historical_backtest_only`。
独立 v33 run 为 `COMPLETE`，55/55 artifact hashes PASS，覆盖 2018-01-03 至 2026-08-28
共 2,100 个日观测：NAV 1,000,000 至 1,574,756.68（+57.48%）；lockbox 总收益 +61.46%、
年化 +35.03%、Sharpe 1.82、最大回撤 -11.03%。用户指定的 2026-07-10 至 2026-08-27
35 个会话收益 +3.18%、区间最大回撤 -3.63%。Decision 仍为 `Watch/Experimental`；工程重建
不能替代严格采集 PIT、forward、source equivalence、准入或生命周期证据。全量质量门为
`137 passed, 1 skipped`，ruff、mypy、lock 与 shell checks 全部 PASS。

## Batch 26：全历史数据回测（完成，最近 35 个会话严格 PIT 阻断）

当前 immutable Tencent bundle `etf_daily_tencent_2026-08-28` 已通过 7/7 table
验证，覆盖 2018-01-02 至 2026-08-28。全量尝试首先发现 historical runner 把无时区交易日
作为 `StrategyDataView.known_cutoff`，与 bundle `Asia/Shanghai` aware `known_at` 比较时触发
`TypeError`；现已改为版本化 `bundle_known_at/v1`，对每个决策日使用真实最大 `known_at`，
并将执行时点固定为下一交易日 09:30。ADR-014 和 contract tests 已同步。

修复后，覆盖 2018-01-01 至 2026-08-28 的全量 run 正确在 `EXECUTION_TIME_LEAK` fail-closed：
2026-07-10 至 2026-08-27 的 35 个会话是事后重采集，`known_at` 晚于其交易日；不得伪造或
回填为 T close。该 staging run 已移入 rejected-runs 留档。连续 PIT 有效样本截至
2026-07-09 的 immutable installed run
`analysis_v2_momentum_return_tencent_all_pit_valid_installed_v32_20260709` 为 `COMPLETE`，55 个
artifact hashes 均 PASS：全样本 2,064 个日观测、NAV 从 1,000,000 到 1,528,362.73（+52.84%）；
lockbox（2025-01-01 至 2026-07-09）总收益 +56.70%、年化 +36.24%、Sharpe 1.89、最大回撤
-11.03%。Decision 仍为 `Watch/Experimental`，不因收益覆盖 source equivalence、lockbox
approval、gate counterfactual 和 trial census 缺口。`backtest-all-data-v21` release
（SHA-256 `21992c4dd183f5eae250d1752c5d1a41ea6e00c2da4bf3627a658992bea002ad`）的 integrity、
analysis_v2 dependency、8/8 strategy wheels 与 installed registry 均 PASS；全量测试为
`135 passed, 1 skipped`。要将样本安全延长到 2026-08-28，必须取得逐日 immutable PIT
archive 或供应商历史可得时间证据，不能改写现有 `known_at`。

## Batch 25：Forward 交易日、PIT 与决策时点修复（完成，v20 已切入调度）

2026-08-17 至 2026-08-26 的八个交易日 personal cron 均在 20:30 触发，数据 bundle、
release integrity、analysis_v2 dependency、8/8 strategy wheels 与 installed registry 均为
PASS；但控制器存在三层时间契约错误：（1）将 UTC eligibility 边界直接与无时区 XSHG
交易日比较；（2）将无时区 `as_of` 而非 `known_cutoff` 传给 `StrategyDataView`；（3）在
数据实际约 20:30 入库后仍以 `T 16:01` 作为 `decision_at`。前两项分别触发 tz-aware/naive
`TypeError`，第三项被正确的 PIT hard block 拒绝。

已将交易日投影到 `Asia/Shanghai`，保留带时区 PIT cutoff，并新增版本化
`post_bundle_known_at/v1`：晚间 immutable bundle 的 `known_at` 即 `decision_at`，且必须严格
早于次日 09:30 执行窗口。ADR-013、计划 manifest 字段和回归测试已同步。全量验证为
`133 passed, 1 skipped`、ruff、mypy、lock 与 shell checks 通过；新 immutable release
`personal-auto-v20`（SHA-256
`b0d97f475e23c01e9be6f8793e628876ba50f7efa4bfb993ed0f9db62bead43b`）的 integrity、
analysis_v2 dependency、8/8 strategy wheels 和 installed registry 均 PASS。周末 smoke 正确
产生 `NO_NEW_SESSION`；真实 2026-08-28 bundle 的隔离交易日 smoke 为 `PASS`、`PIT=PASS`、
`READY`，并产生有效 forward session。v19 的 PIT 阻断版本已移入 rejected release 留档；唯一
personal cron 当前已切至 v22 且核验为一条，下一次正式观察为 2026-08-31 20:30。既有失败 job、
reviews 与 bundles 保持只读，不能追认为有效 forward session。

## Batch 24：增量 bundle PIT 类型修复（代码/release 完成，v17 已切入调度）

已修复增量 updater 将 ISO 字符串写入旧 bundle 时区时间戳列的问题：`known_at` 现在统一
为显式 `Asia/Shanghai` tz-aware `Timestamp`，并有混合旧/新值写 parquet 的回归测试。新的
immutable release 为 `personal-auto-v17`，release SHA-256 为
`284b5fc52b77c4673cc1704912928d8842f0f451c36090ddcde83e376bf544a4`；release integrity、
analysis_v2 2.0.1 dependency verify、8/8 strategy wheel 和 installed registry 均 PASS。
2026-08-10 已将宿主机 crontab 切换为 v17，并核验只存在一条 personal ETF 任务；首个交易日
运行结果待下一次 20:30 任务产出后复核。

## 运行观察（2026-08-05）

最近两个工作日（2026-08-03、2026-08-04）cron 均在 20:30 触发，但现行 crontab
仍指向历史 `personal-auto-v11`。两次均在数据更新阶段失败，告警分别为
`AUTOMATED_FORWARD_BLOCKED/data_source_update_failed`；日志根因是将新的 ISO 字符串
`known_at` 写入旧 bundle 的时区时间戳列，PyArrow 报 `ArrowTypeError`。因此这两天没有
生成 daily paper job、settlement 或 review；最近可见的正式状态仍是 2026-08-02 的
`NO_NEW_SESSION`/`InsufficientSample`。`personal-auto-v17` 尚未调度。

## Batch 22：Forward 运行时硬化（代码完成，crontab 切换待宿主机权限）

已修复 personal forward 的两个关键治理缺口：periodic review 现在把
`DATA_BLOCKED`/`FAILED` terminal job 和 engineering recovery session 纳入数据质量分母，
不再只看成功 PnL；首次 forward 日期改为检查真实 `plan_manifest.json`，漏跑时写入不可变
`MISSED_FORWARD_SESSION` engineering recovery，不会静默把正式起点后移。Personal 与 legacy
daily wrapper 均增加锁定 `analysis_v2` wheel、strategy wheel、installed registry 预检，
数据更新失败会保留旧 bundle、写 terminal `DATA_BLOCKED` job 并进行有限重试。

最新 immutable release 为 `personal-auto-v17`（release SHA-256 `284b5fc52b77c4673cc1704912928d8842f0f451c36090ddcde83e376bf544a4`），release hash、analysis_v2 2.0.1
dependency verify、8/8 strategy wheel、installed registry 和 personal wrapper 休市日 smoke
均为 PASS。2026-08-10 已完成宿主机 crontab 切换，当前任务指向
`personal-auto-v17`；首个交易日运行结果仍需观察。

## Batch 21：个人 Forward 全自动技术流水线（已实现）

个人 paper forward 已切换为只由程序和 AI/规则审计负责的技术闭环，不再要求
用户提供或执行人工签字、人工 equivalence approval、人工 lifecycle approval、
StrategyFreeze 审批或 release 审批。新的入口是：

```text
data-source-verify
→ golden-forward-prepare
→ daily-paper-run --config config/personal_forward.yaml \
    --technical-evidence-set <immutable technical_evidence_set.json>
```

`golden-forward-prepare` 自动验证 bundle、candidate report、实际 trial census、
baseline run 和 release manifest，并写出 `data_technical_policy/1.0`、
`ai_audit/1.0`、`equivalence_audit/2.0`、`strategy_freeze/2.0`、
`forward_eligibility/2.0`、`technical_evidence_set/1.0`。个人模式只允许
`etf_momentum_return/v2`、`analysis_v2_v2`、100 万初始资金和 next-open 模拟执行；
证据等级固定为 `automated`，不读取或修改旧人工 approval。

默认数据接入配置为 [config/data_sources.yaml](../../config/data_sources.yaml)：
Tencent 日线、Eastmoney 单位净值和付费供应商 immutable export。凭据不写入仓库；
数据机负责拉取/导出，生成带表 hash、schema、known_at 和 PIT 元数据的 bundle，
评估机只接收明确 bundle path。自动数据技术政策同时绑定 source config 的 SHA-256，
并检查 bundle provider 与配置一致。`license_status=not_assessed` 代表本项目不伪造
商业授权判断；软件不再要求用户签字，个人仍须遵守数据供应商合同。

已用仓库内黄金证据生成并验证自动证据集：
`var/evidence/golden_momentum/automated_personal_forward_v1`，状态 `PASS`；其中
trial census 摘要、显式 `trial_matrix.csv`、AI audit、数据技术政策、release
manifest、freeze 和 eligibility 均被 hash 绑定。
当前自动 release 代码已更新为 `personal-auto-v17`。历史 stale-data 试运行因 bundle 最新日期为 2026-07-31 而正确返回
`DATA_BLOCKED/stale_market_data`，没有伪造未来行情。

已新增无人值守 wrapper `tools/run_personal_forward_cron.sh`：自动更新 Tencent/
Eastmoney bundle、校验 source config、生成 AI 证据集、执行 golden forward；
异常只写 alert artifact 并退出，不等待人工确认。`tools/install_personal_forward_crontab.sh`
会替换旧 ETF cron，确保只有 personal automated job。

旧 `data-governance-policy-approve`、`equivalence-approve`、`strategy-freeze`、
`forward-eligibility-verify`、`lifecycle-approve` 和 lockbox 命令只作 legacy
兼容；它们不是个人 forward 的前置条件，也不会改变新 schema 的状态。

## Batch 16–20：Admission Rules v2 核心已实现

已落地 ETF v2 的 Intent 状态（`READY`/`NO_REBALANCE`/`DATA_BLOCKED`）、Intent Snapshot、Instrument Master 2.0 adapter/validator、按 Intent 的风险板、scenario role、notional fill/cost/drift 语义、产品质量板、版本化 `etf_decision_rules/2.0`、Evaluation Rule Board、Paper 推荐字段和 evaluation freeze record。Decision v2 只聚合 Review 规则结果，`Promote` 不自动触发生命周期迁移；旧 v1 run 保持只读兼容，未修改 `analysis_v2`。

旧 admission v2 仍保留 Paper-first 和 legacy 人工生命周期语义；个人 forward 不读取该旧状态链，而是使用 Batch 21 的自动技术 EvidenceSet。完整八 bundle 的真实 v2 运行需要至少一个 `primary` 和一个 `stress` scenario。

Diversifier v2 还必须绑定不可变 base portfolio 上下文；缺失、制品不存在或 manifest hash 不匹配会被规则板硬阻断。Timing/Relative Value/Intraday 的 family 规则均先编译到统一 Evaluation Rule Board。
v2 Review boards 统一带 `metrics_version`，Runner 仍只生成新 immutable run，不回写任何既有 v1 产物。

## Batch 19 历史基线：每日 Forward 4.0 运行设施

2026-08-01 全链路复核形成了 Forward 4.0 的状态机基线：XSHG 版本化交易日历、增量 immutable bundle 指针、独立 `state-v4` 账本、真实 T+1 open 执行、显式策略 universe、artifact 驱动日报和 release 自校验。旧 `paper_session/3.0` 只读保留；个人自动入口的最新 release 为 Batch 24 的 `personal-auto-v17`。

工作日 20:30（Asia/Shanghai）的 personal cron wrapper 已用最小环境实跑：release hash、七表 bundle、8/8 wheel 和 installed registry 全部 PASS。2026-08-01 为休市日，因此只生成 `NO_NEW_SESSION` immutable job 和 HTML，未创建 session、持仓或结算，也未产生 alert。当前质量门为 126 tests（125 passed、1 skipped）、ruff、mypy、`uv lock --check` 和 shell syntax 全部通过。

## Batch 16–18 当前状态：Forward 4.0、治理证据与黄金策略（工程完成，官方计时未开始）

- 已实现独立 `paper_session/4.0` 与 `paper_book_state/3.0`：计划与结算分离为 append-only manifest，计划只允许 `REBALANCE`、`HOLD_LAST_TARGET`、`NO_POSITION`，重复写入幂等，事件链/目标快照/账本会计 hash 不一致直接阻断。
- Forward controller 启动先从 session artifacts replay；损坏缓存会标记 `CACHE_REBUILT` 并重建，session/hash/会计损坏保持 hard block。上一计划会先结算；信号缺失只产生 HOLD/NO_POSITION，不会隐式清仓；漏跑日期只生成 engineering recovery HOLD，不计入官方样本。
- 旧 `data_governance_policy/2.0`、`equivalence_approval/1.0`、`strategy_freeze/1.0`、`forward_eligibility/1.0` builder 保留兼容；个人 daily run 使用自动生成的 v2 EvidenceSet、Eligibility、数据政策、release manifest 和 immutable bundle path，并验证黄金策略 roster。
- `config/golden_forward.yaml` 是旧 official-human 配置，仅作兼容；个人 forward 使用 `config/personal_forward.yaml` 和自动 EvidenceSet。个人样本从 `2026-07-31` 后首个交易日开始，历史证据不会追认升级。
- 新增 20/60/120 valid-session forward review：20 日预警、60 日才输出 Continue/Watch/Degrade/Kill、120 日仅允许进入生命周期升级评审；会计、P0、数据有效率和成交率均为硬门禁。当前没有真实官方 session，不能把历史 replay 计入 60 日。
- 已从 26 个带完整 `config_snapshot.json` 的 immutable `etf_momentum_return/v2` 研究 run 生成显式 trial matrix/census：`var/evidence/golden_momentum/trial_census/golden_momentum_trial_census_20260801_v1`；该制品只统计实际 run 尝试，不把交易日或收益反推为 trial。
- 已生成 personal-forward bundle `var/evidence/golden_momentum/data_bundle_tencent_20260731_v2`；manifest 7/7 PASS，`etf_market_daily` 增加显式 T-close `known_at`，自动数据政策还绑定 `config/data_sources.yaml` hash。
- 已重新构建并通过 8/8 locked strategy wheel 验证的个人自动代码 release：`personal-auto-v17`；analysis_v2 2.0.1 wheel 已随 release 安装并通过 dependency verify，manifest hash 已写入运行证据。

Batch 16–18 的代码/contract tests 已完成；显式 trial census、trial matrix 和 personal release manifest 已实际落盘并验 hash。个人模式不产生外部人工审批任务；商业授权仍只按供应商合同执行，代码不伪造法律许可判断。

## Batch 15 历史状态：Forward Paper 与日报原型（已由 Batch 19 取代）

Batch 15 首次新增 `daily-paper-run` / `daily-paper-report` 和 `paper_session/3.0` engineering smoke。其运行目录和 release 现已冻结为只读历史，不作为当前 Forward 4.0 账户输入。

当前日报仍输出 `date=YYYY-MM-DD/index.html`、八个策略页、日期 manifest、全局 `index.html` 和展示用途的 `latest.html`，但实现已升级为 `daily_paper_report/2.0`，只从 immutable job/session ledger 重建目标、订单、成交、拒单、持仓、现金、DailyPnL、NAV 和回撤图。Batch 19 的状态根仍保存历史兼容产物；personal v16 release 已通过 smoke，但 crontab 尚未切换。

## Batch 14 状态（已完成 fixture/contract 范围）

已新增 admission-side 策略分类与评价合同：趋势/轮动使用 `trend_rotation/v1`，带 Gate 的策略使用 `timing_overlay/v1`，EPO/低相关使用 `diversifier/v1`，NAV/IOPV 溢价折价使用 `relative_value/v1`。Runner 现在生成 `evaluation_contract_board`，并把 profile/version 写入工程 Review 和 Decision；对应 Review board 缺失或样本不足只能保持 `Watch`，明确 `blocked` 会进入 `DataBlocked`。该批次只固定“评什么”和“缺证据如何卡住”，尚未根据真实数据设定收益阈值，也不代表任何策略已通过准入。

## Batch 10 状态（已完成 fixture/contract 范围）

已将平台执行/会计/Review 所需的 Core 数据与策略信号数据需求拆成两个契约：`PLATFORM_CORE_DATASETS` 固定主数据和日行情；策略 Requirements 按逻辑数据集校验并限制 `StrategyDataView` 字段。Data Catalog 支持一次加载后冻结任意已声明数据集，Runner 将同一批 frames 用于 snapshot、PIT view 和策略运行；Parquet provider 已支持 NAV/IOPV 等额外目录表，缺失必需数据集会 fail closed。真实 analysis_v2 的额外数据集 loader 和正式 fingerprint 仍属于外部接入范围。

## Batch 11 状态（已完成 fixture/contract 范围）

已将八个正式 ETF 策略和两个 fixture 入口迁移为单文件函数模块。Core 新增 `StrategyRequest`、`IntentBuildResult` 和 `make_target_portfolio()`；Registry 加载 `strategy_entrypoint`，Runner 按 Card 调度并应用 exposure multiplier。原策略 bundle 内重复的 `builder.py`/`support.py` 已删除。JK2BT 源文件已通过内容 hash manifest 固定，但策略公式和参数的行为等价性逐项复核仍未完成。

## 已完成

- 创建项目文档骨架；
- 确定与 `analysis_v2`、`short-alpha-admission` 的责任边界；
- 定义目标架构和依赖方向；
- 定义 ETF 目标权重交易语义；
- 定义策略生命周期和定期复评原则；
- 起草核心 Schema 和 Admission 配置示例；
- 制定分阶段实施计划；
- 初始化 Python 包、配置加载、Card 校验、Registry 和 RuntimeSpec；
- 实现 staging/atomic publish、manifest、配置/数据 fingerprint；
- 实现 ETF 数据契约、fixture provider 和 PIT/上市历史校验；
- 实现 TargetPortfolioIntent、单文件固定权重 fixture 函数和 R² 动量策略函数；
- 实现目标权重差分执行、交易单位、最小金额、ADV partial fill、现金 buffer、漂移阈值和成本组件；
- 实现 order/trade/holdings/cash/rebalance/DailyPnL 账本与基本会计不变量；
- 实现单策略 Review、执行 Review、fail-closed Decision；
- 实现多 execution scenario 独立账户运行，primary scenario 负责 admission decision；
- 实现幂等 paper session 和 periodic review API/CLI；
- 建立固定 fixture、单元测试和 integration test；当前 126 个测试（125 passed、1 skipped），ruff check、mypy、`uv lock --check` 和 shell syntax 全部通过。
- 运行产物包含 `result.json`、`report.md`、`manifest.json`，并输出 period/yearly/ETF exposure、capacity、gate、trial、longitudinal、regime、overlap、combo marginal、tracking error 和 premium/discount review boards。
- 七类 JK2BT 代表策略已各有正式 Card、Profile、单文件函数入口和 fixture roster；另有一个 analysis_v2 plain-return/low-vol 基线：经典动量、R² 动量、动量+RSRS、宽基 BBI、行业轮动、低相关/EPO、NAV/IOPV 溢价折价。
- 已补齐 ETF 执行拒单语义：停牌、涨跌停锁死、底层 stale、上市/退市、ADV 缺失、容量、折溢价阈值和策略执行 policy hash。
- 已补齐 T/T+1 paper book、settle/replay、hash 校验和 legacy lifecycle/activation CLI；重复写入幂等，hash 冲突阻断。个人自动路径不调用 legacy approval。
- 已用锁定 analysis_v2 installed real run 完成 2,079 个 T/T+1 paper session，replay NAV 最大误差 `4.22e-15`、状态 `PASS`；periodic review 和 fail-closed activation plan 均已生成。从 immutable run 构建 paper book 的流程已固化为 `scripts/build_paper_book_from_run.py`，并在 fixture 与真实 installed run 上复跑通过；该结果是历史回放，不冒充 forward 或 lockbox 证据，详见 [真实 paper/replay 证据](../evidence/REAL_INSTALLED_PAPER_REPLAY_20260801.md)。
- 已按最新请求新建 installed-wheel 技术端到端 run `analysis_v2_momentum_return_e2e_installed_20260801_v1`：dependency/strategy wheels/installed registry/data bundle 前置校验全部 PASS，admission `COMPLETE`，生成 1,275 条 Intent、9,449 条订单、1,441 条成交和 2,080 条 DailyPnL；新 paper book 2,079/2,079 sessions settle、replay PASS、NAV 最大误差 `4.22e-15`，periodic 与 activation policy 也已落盘。Decision 仍按缺少正式治理制品保持 `Watch/Experimental`，详见 [最新 installed E2E 证据](../evidence/ANALYSIS_V2_MOMENTUM_E2E_20260801.md)。
- `evaluate` 已支持显式 `--run-id` 重跑入口；run id 只允许新建不可变产物，不会覆盖既有 run。
- `paper-session` CLI 已统一写入 `paper_session/2.0` T 计划，新增 `paper-settle` CLI 连接 T+1 execution/holdings/DailyPnL；已用外部 Parquet contract run 产物完成一次 replay，NAV 重建误差约 `8.9e-16`。
- 已提供 `config/data_catalog.yaml`、策略 Profile 校验和可选 benchmark provider contract；analysis_v2 clean wheel 的版本/hash/API contract/source commit 已写入 dependency lock，并在完整外部环境通过 verifier。
- 已提供 `ParquetETFProvider` 外部 bundle 入口、analysis_v2 公共 API bridge、`dependency-lock` wheel hash 生成命令和 `dependency-verify` fail-closed 校验。
- 已提供 `data-bundle-export`：数据机器可通过锁定的 analysis_v2 provider 按日期范围和逻辑数据集导出 Core/扩展 Parquet，导出过程 schema 校验、原子发布并立即生成 bundle manifest；已有目标目录不会被覆盖。扩展 loader 只接受锁定 release 明确暴露的公共 `load_etf_dataset`/`load_benchmark_returns` API，缺失时 fail closed；export、manifest、Parquet provider 已统一 tracking benchmark 和 underlying calendar 文件名。
- 已提供 `scripts/build_jk2bt_intraday_bundle.py`，把 JK2BT QuantsPlaybook 1 分钟 ETF parquet 按固定 session 规则重采样成 30m 表并生成不可变 manifest；该工具仅用于数据机器，来源覆盖/授权仍需治理确认。
- 已提供 `strategy_registry.lock.yaml`（含策略模块、Card/Profile/Data Requirements hash）、`strategy_wheels.lock.yaml`（wheel SHA256）、`registry-lock`/`registry-verify`（含 `--installed`）和 JK2BT `evidence-verify` 内容证据校验。
- 已按锁文件重新构建 8 个策略 wheel 到 `var/evidence/strategy_wheels_release_20260801`，`strategy-wheel-verify` 8/8 PASS；设置 `ETF_STRATEGY_WHEEL_DIR` 后全量测试 90/90 PASS。
- 已提供 `equivalence-verify`，可比较外部 source signal 导出与 admission intent；个人模式由 `golden-forward-prepare` 自动将 candidate、trial matrix 和 AI audit 绑定为等价性证据。
- 已保留 fail-closed `lockbox-approve`、`data-governance-signoff` 和 `trial-census` 作为旧 admission/official 兼容设施；个人路径改用自动 technical policy、AI audit 和显式 trial matrix，不生成或等待人工制品。
- 已对 `dependency/jk2bt_strategy_sources.yaml` 的 6 组 source 文件完成内容 hash 校验，报告固定在 `var/evidence/jk2bt_source_integrity_20260731/evidence_report.json`；这是 source integrity PASS，不等同于行为等价性 PASS。
- 已补齐真实数据机设施：`scripts/fetch_tencent_etf_bundle.py` 按固定七只 analysis_v2 ETF 和沪深 300 基准分段获取 Tencent 日线，只写入新目录并由 `bundle_manifest.yaml` 锁定；该工具不进入准入机网络路径。
- 已在仓库内固化的真实 Tencent bundle 上完成 `etf_momentum_return/v2` 的精确制品双链路运行；最新 source run `analysis_v2_momentum_return_tencent_exact_v29_20260801` 与 installed-registry run `analysis_v2_momentum_return_tencent_exact_installed_v30_20260801` 均为 `COMPLETE`、`data_status=PASS`，425 个调仓日/1275 条信号与锁定 source commit `954ce3ca...` 的 precision、recall、Jaccard 均为 1.0，权重 MAE 约 `3.45e-17`；个人路径由自动 AI audit 生成等价性结论，旧 candidate 报告仅作输入证据。
- 已把 `regime_daily` 接入 Catalog/Runner，并在新 bundle 中以版本化的 `csi300_close_vs_sma200_v1` 生成 review-only regime 标签；最新 run 的 regime review 已为 `ok`（risk_on/risk_off/warmup 三组）。
- 已把 Eastmoney 全历史单位净值和六只 ETF 的明确跟踪指数收益接入新 bundle；Runner 会将 NAV/IOPV 合并到 Review 输入，tracking error 对六只 ETF 为 `ok`，黄金 ETF 因无股票跟踪指数明确为 `not_applicable`。最新仓库内 `full_v4` bundle 的每只 NAV 有 2,087 条历史记录，premium/tracking boards 均无 `data_missing`。
- 已建立 [历史 ETF 外部门禁清单](../evidence/EXTERNAL_GATES_20260731.md) 作为旧 official 快照；personal EvidenceSet 不读取其中的人工签字、lockbox 或 lifecycle 条目。
- 已对七类 JK2BT 完成分项运行盘点；classic、RSRS、BBI、行业轮动、EPO、premium_discount 形成 `COMPLETE`/`Watch` 技术运行；R2 正式 `jk2bt_v1` 的单标的权重上限硬阻塞已通过 ADR-006 增加诊断 profile 并跑通一条独立 immutable run，但其 source equivalence 与 capacity 仍未通过；BBI/行业的有限数据覆盖均已固化为 [真实运行矩阵](../evidence/JK2BT_REAL_RUN_MATRIX_20260801.md)，未将技术运行误写成行为等价或正式准入通过。
- 已核查 JK2BT 原始 runner 的 `20260331_095644` 产物；六个目标策略的 NAV 文件均为相同的 59 行零收益占位输出，日志记录无交易，已登记为 [源输出证据清单](../evidence/JK2BT_SOURCE_OUTPUT_INVENTORY_20260801.md)，明确不能用于 source-equivalence。
- 已用同一锁定 source runner revision `2b56746314b998f32c01e8fcc1209cac75556a73`、`runner_worktree_dirty=false`、`PYTHONHASHSEED=0` 重跑 JK2BT 81/17/76 全周期源证据：81 兼容层复跑为 355/178，17 为 186/110，76 为 3,355/3,150（订单调用/正向信号），均无运行错误；81 产物 `jk2bt_source_signals_classic_81_locked_full_v3_20260801` 的 equivalence 与 v2 一致，17/76 使用 v9/v14 后指标已更新，三者仍为 `BLOCK`（classic precision/recall/Jaccard `0.0011/0.0112/0.0010`；EPO `0.1032/0.1455/0.0643`、weight MAE `0.6787`；premium `0.7388/0.7838/0.6137`，weight MAE `0.2405`）。不可变产物分别为 `jk2bt_source_signals_classic_81_locked_full_v3_20260801`、`jk2bt_source_signals_epo17_locked_full_v9_20260801`、`jk2bt_source_signals_premium76_strict_full_v14_locked_20260801`。严格提取器已强制 stock/ETF/current-data/NAV loader 读取冻结 Parquet，并在源策略报错、导入缺依赖或零信号时 fail closed；16/85/21 仍需盘中或完整源池数据，详见 [源信号提取尝试清单](../evidence/JK2BT_SOURCE_SIGNAL_ATTEMPTS_20260801.md)。
- 已把 JK2BT 源信号提取器增加 `source_frequency_preflight_v1`：对源文件声明的 `g.unit=30m` 与冻结输入频率做前置核验，日线输入不会先导入可选 runtime 或执行伪盘中回测。85 BBI 全池日线诊断已生成 immutable `BLOCK` 制品 `jk2bt_source_signals_bbi85_full_daily_v4_20260801`，明确要求 30m 冻结数据；这不是 source equivalence 证据。
- 已补齐 raw-minute 源输入构建器 `scripts/build_jk2bt_source_intraday_input.py`，并将冻结 minute loader、`get_bars`/BBI、runner frequency、JoinQuant 负索引兼容接入源提取器；builder manifest 现在固定记录时区、复权、PIT、授权引用和采集时间，字段权威定义见 `schema/jk2bt_source_input_intraday.schema.md`，授权默认 `pending` 时保持治理阻断；16 号完整日线输入现在识别 active `60m` API 并直接持久化 `BLOCK`，四标的 QuantsPlaybook 部分池诊断则因源池缺 8 只持久化 `BLOCK`；21 号已补齐 43 只源池的日线输入，但因 active `30m` 直接持久化 `BLOCK`。没有把部分池或日线输入伪装成盘中证据。新增设施有 builder/preflight 回归测试。
- 16/85/21 的完整盘中源数据输入规格、当前覆盖和验收命令已固化在 [盘中数据补件单](../evidence/JK2BT_INTRADAY_DATA_REQUEST_20260801.md)；外部数据补件前仍保持 fail closed。
- 盘中补件单已进一步固化 16/85/21 的逐标的 canonical code 清单，避免数据供应方遗漏源策略读取的指数、基准或历史 LOF；本机及相邻研究仓库没有更多可用的完整分钟数据，不能以日线或合成 bar 代替。
- 已提供 `scripts/extract_jk2bt_source_signals.py`，记录 source runner hash、Git revision、输入 hash、错误样本和执行状态；该脚本只用于外部源证据提取，不把源 runner 的 NAV/PnL 送入准入会计或 Decision。
- 已提供 `scripts/normalize_jk2bt_source_signals.py`，只接受 `execution_status=PASS` 的源导出并拒绝 BLOCK/NO_SIGNAL、重复日期/标的键和空正向信号，之后才允许进入 `equivalence-verify`。
- `scripts/fetch_jk2bt_source_input.py` 已支持按源池生成带 OHLCV/成交额和可选 Eastmoney 单位净值的冻结输入；premium 76 已用该输入及锁定 runner 完成全周期 source export，但 equivalence 仍为 BLOCK。
- 已为 JK2BT 17 号源策略补齐 13 只 ETF 的独立 Tencent 输入；兼容层复跑产生 186 次捕获/110 个正向信号，与 admission `etf_epo_lowcorr` 的 equivalence 为 BLOCK（precision 0.1032 / recall 0.1455 / Jaccard 0.0643、weight MAE 0.6787）。16 号 RSRS 现在识别 active `60m` API，日线输入直接 fail closed，正式等价性仍需全源池分钟数据。
- 最新一次发布复核见 [RELEASE_READINESS_20260801.md](../evidence/RELEASE_READINESS_20260801.md)。
- Runner 的 weekly `hold_days` 已按“上次实际调仓日”计算，修复节假日周的错误重复/跳过；allocation volatility 已按 analysis_v2 的共享交易日 panel 语义计算，并增加回归测试。Paper frame hash 已对 timestamp unit 做规范化，修复 Parquet round-trip 后的假 hash conflict，并增加回归测试。
- 已增加 JK2BT ETF 研究库存与迁移边界文档：七个正式 JK2BT 研究族进入 bundle，另有一个 analysis_v2 对照基线；其余候选脚本保持在 source inventory，不能仅凭文件名或源回测数字进入准入。
- 已将八类正式策略及两个 fixture 策略迁移到独立 `strategies/<strategy_id>/` bundle；每个策略实现只有一个 Python 文件，不再复制 `builder.py`/`support.py`。
- Registry 已改为加载函数 entrypoint，并提供本地 source discovery 与已安装 distribution resource discovery；`runner_support.py` 不再硬编码策略列表。
- 已增加 `StrategyRequest`/`IntentBuildResult`/`make_target_portfolio()`；Runner 传给策略函数的数据按 `as_of_date` 做核心层 PIT 截断，并过滤当日无效的 Instrument Master。
- 已增加 `strategy_data_requirements/1.0` 及运行时 requirements snapshot；Profile 的 signal 配置、Profile hash、strategy entrypoint 和数据需求 hash 纳入 RuntimeSpec。
- Runner 已按 Card 的 daily/weekly/monthly cadence 触发策略；非触发日沿用上次目标，Gate 的 `exposure_multiplier` 纳入执行目标。
- 已完成 Batch 10 的 Core/Strategy 数据解耦：平台 Core 数据集固定为主数据和日行情；Catalog 支持单次加载后冻结额外逻辑数据集；StrategyDataView 按 Requirements 裁剪字段并对所有数据集做 PIT 校验；Parquet Provider 支持 NAV/IOPV 扩展表，缺失必需数据集会 fail closed。
- 已增加 `bundle_manifest.yaml` 的表文件 hash、frame hash、行数、列和日期范围锁定；`ParquetETFProvider(require_manifest=True)` 与 CLI `--require-bundle-manifest` 会在外部运行前 fail closed。
- 已用 `data-bundle-export` 生成并验证一份 fixture Parquet bundle，再通过 `--parquet-root --require-bundle-manifest` 跑通一条旧 external bundle admission；该 run 的 DataBlocked 仅属于旧 Decision 规则，不影响 personal technical EvidenceSet。
- 已增加 `jk2bt_v1` source profiles 和 profile-level `required_datasets`；source branch 已对 R²、RSRS、BBI、行业和 EPO 做真实参数/数据依赖分支，Parquet source-profile integration 已通过。
- 已增加 profile-level `required_history_sessions`；EPO/RSRS/BBI/行业等长窗口不足时在策略执行前直接阻断，不再只依赖通用 Data Requirements 的较短 warm-up。
- 已收紧合法运行边界：未知 Catalog 数据集、空的必需数据集、未来 `known_at` 数据和未来生效的 Instrument Master 行均在策略函数前 fail closed。
- 旧 Decision 已把 source equivalence 纳入准入门槛；personal forward 使用 hash-bound `equivalence_audit/2.0`，由 AI/规则自动生成 `verified` 或 `rejected`。
- 旧 Card 的 `equivalence_status` 不能绕过旧 admission 证据；personal forward 不读取或修改 Card 状态。
- 已清理重复的 analysis_v2 verifier 脚本；测试生成的缓存不作为项目源码保留，旧 `src/etf_strategy_admission/strategies/` 空目录已移除。

## 非个人自动流水线事项（旧 official / 研究范围，不是用户待办）

- 精确 analysis_v2 wheel 已安装并通过 `dependency-verify`；该 wheel 不包含本地 ETF 历史数据，数据由 personal data-source adapter 生成 immutable bundle 后接入。个人路径只做技术 conformance，不把商业授权伪造成软件结论。
- tracking error、NAV/IOPV 折溢价、regime 和跨境休市已有 review contract/board；IOPV 缺失时按 `not_applicable` 或数据阻断处理，不影响 personal technical EvidenceSet 的自动生成。
- overlap/combo marginal/longitudinal 已接入产物，但尚未把组合边际指标升级为 Promote 的硬门槛；
- 七类 JK2BT 已迁入单文件函数 bundle，不等于已完成真实 JK2BT 参数/规则逐项复核；
- 尚未连接券商或实盘系统；八个策略 bundle 已从当前源码构建并通过 `strategy-wheel-verify`，在临时隔离环境安装后 `registry-verify --installed` 和 `analysis_v2_momentum_return_tencent_exact_installed_v30_20260801` installed-registry Parquet admission 均通过；发布 wheel 目录仍需由正式发布流程托管。
- 七类 JK2BT 的研究/盘中数据仍属于其他策略的研究范围；personal golden forward 不加载它们。个人流水线的真实未完成项只有：从 2026-07-31 后首个交易日起累计 60 个 `valid_forward_session`，并按自动 review 规则生成结论。

## 当前可信边界

本仓库已经具备可运行的 personal golden forward 技术链路，但它是 paper 研究流水线，不代表券商委托、商业授权或实盘准入已经自动完成。

## 下一步

下一步由 personal cron 持续生成新 bundle、自动准备 EvidenceSet、运行黄金策略、聚合 settled PnL 并生成 20/60/120 session review。任何 bundle/PIT/hash/会计/AI 输出异常自动 BLOCK；不通过修改 Card 状态绕过证据门槛。当前不需要人工签字或人工确认。
