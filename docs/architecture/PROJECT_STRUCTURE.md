# 项目结构

本项目将 admission core 与策略 bundle 分离。新增策略应只增加或升级 `strategies/<strategy_id>/`，不修改 `src/etf_strategy_admission`。

```text
etf-strategy-admission/
├── src/etf_strategy_admission/           # 冻结的 admission core（按 L0–L3 分层，见下文）
│   ├── accounting/                       # 目标权重会计
│   ├── data/                             # Provider、Catalog、PIT StrategyDataView、fetchers
│   ├── decision/                         # 通用 fail-closed decision engine
│   ├── dependency/                       # analysis_v2 / wheel / registry 锁与等效性校验
│   ├── execution/                        # 通用 ETF 执行语义与模拟器
│   ├── integrations/                     # 外部桥接（如 analysis_v2_bridge）
│   ├── intent/                           # Intent schema/validation
│   ├── portfolio/                        # 组合聚合、回测与增强
│   ├── review/                           # 通用 Review boards、指标与过拟合评估
│   ├── cli.py                            # CLI 入口
│   ├── registry.py                       # 外部 bundle discovery
│   ├── runtime_spec.py                   # Card/Profile/数据需求运行快照
│   └── runner.py                         # 通用 application orchestration
├── strategies/
│   ├── <strategy_id>/                    # 一个策略的完整 bundle
│   │   ├── strategy.yaml                 # Card
│   │   ├── data_requirements.yaml        # 逻辑数据和因子需求
│   │   ├── profiles/                     # 已批准 Profile
│   │   ├── pyproject.toml                # 独立 wheel/entry point
│   │   ├── etf_<name>.py                 # 该策略唯一的 Python 实现文件
│   │   ├── fixtures/                     # 策略专属 fixture
│   │   └── tests/                        # 可选：策略专属 contract tests
├── config/
│   ├── admission*.yaml                   # 跨策略运行范围和执行场景
│   ├── data_catalog.yaml                 # 平台逻辑数据目录
│   ├── data_sources.yaml                 # 数据源配置
│   ├── daily_paper*.yaml                 # 日度模拟盘与组合配置
│   ├── instrument_catalog.yaml           # 标的目录
│   └── universe_memberships.yaml         # 宇宙成员定义
├── schema/                               # 跨策略稳定 schema（状态见下文）
├── dependency/                           # analysis_v2 与策略 wheel/registry 固定依赖锁
├── scripts/                              # 数据拉取、PIT bundle 构建、压力测试与汇总脚本
├── tools/                                # 发布构建、crontab 安装、GHA/cron 运行与完整性校验工具
├── .github/workflows/                    # 组合模拟盘与健康检查 GitHub Actions 工作流
├── docs/                                 # 架构、审计、迁移与运行文档
├── tests/                                # core contract/unit/integration tests 及 tests/factories.py
└── var/                                  # 不可变运行产物（运行期生成）
```

## L0–L3 模块化单体分层架构

`src/etf_strategy_admission/` 按 **L0–L3 模块化单体**组织，依赖严格单向（`L0` 不依赖 `L1/L2/L3/cli`；`L1` 不依赖 `L2/L3/cli`；`L2` 不依赖 `L3/cli`；`L3` 不依赖 `L1/L2/cli`），并由 `pyproject.toml` `[tool.importlinter]` 与 `tests/unit/test_architecture_layer_boundaries.py` 强制校验。旧顶层模块名（`runner.py`、`periodic.py`、`automated_governance.py`、`daily_paper.py`、`forward.py`、`paper.py`、`paper_book.py`、`daily_report.py`、`portfolio/backtest.py` 等）保留为向后兼容薄门面（Facade）。

| 层级 | 逻辑职责 | 核心包与模块 | 向后兼容门面 |
| :--- | :--- | :--- | :--- |
| **L0 共享内核** | 原子 I/O、哈希、严格解析、A 股交易日/年化口径、策略能力注册表、数据契约/PIT 视图/复权、Intent、执行模拟、会计与依赖锁 | `core/`, `registry_capabilities.py`, `data/`, `intent/`, `execution/`, `accounting/`, `dependency/`, `models.py`, `primitives.py`, `strategy_api.py`, `config.py`, `artifacts.py`, `taxonomy.py`, `runtime_spec.py`, `registry.py` | `primitives.py`, `artifacts.py` |
| **L1 准入与治理** | 准入评估编排、场景回放、审查板输出、周期复核、规则集、决策引擎与自动化治理 | `admission/` (`engine/`, `periodic.py`), `governance/` (`store.py`, `automated.py`, `manual.py`), `rules/` (`definitions.py`, `compiler.py`, `builder.py`), `decision/`, `review/` | `runner.py`, `periodic.py`, `automated_governance.py` |
| **L2 研究与组合优化** | 多策略组合回测、权重聚合与 FPE 优化研究 | `research/` (`backtest/`, `review/`), `portfolio/` | `portfolio/backtest.py`, `review/portfolio.py` |
| **L3 运行时与模拟盘** | 日度模拟盘调度、结算、组合层、前瞻状态机、Paper Book 与日报渲染 | `runtime/` (`paper/`, `state/`, `reporting/`) | `daily_paper.py`, `forward.py`, `paper.py`, `paper_book.py`, `daily_report.py` |
| **CLI 入口层** | 按域拆分的命令行子命令路由 | `cli/` (`__init__.py`, `__main__.py`, `common.py`, `eval_cmd.py`, `gov_cmd.py`, `paper_cmd.py`, `research_cmd.py`) | `etf-admission` / `python -m etf_strategy_admission.cli` |

## 脚本、工具与 CI 工作流

- **`scripts/`**：数据采集与研究/构建脚本（例如 `fetch_tencent_etf_bundle.py`、`update_tencent_etf_bundle.py`、`build_historical_pit_bundle.py`、`fetch_macro_datasets_akshare.py`、`fetch_orthogonal_datasets_tushare.py`、`run_stress_suite.py`、`summarize_paper_combos.py` 等）。
- **`tools/`**：运维与发布工具（`build_daily_release.sh`、`install_daily_crontab.sh`、`install_personal_forward_crontab.sh`、`run_daily_paper_cron.sh`、`run_personal_forward_cron.sh`、`run_gha_combo_paper.sh`、`release_integrity.py`、`notify_webhook.py`、`audit_paper.py`、`verify_paper_day.py`、`summarize_combo_horse_race.py`、`refresh_strategy_wheels.sh`、`run_v3_gate_diagnostic.py`）。本地默认路径统一通过 `${ETF_ADMISSION_HOME:-$HOME/.etf-strategy-admission}` 配置。
- **`.github/workflows/`**：日度模拟盘组合工作流 `paper-combo-*.yml`（A–P 共 16 个组合）以及健康检查工作流 `paper-health.yml`。

## `schema/*.schema.md` 引用状态

截至当前提交，`schema/` 下共 **30** 个 `*.schema.md` 文件：

- **已在代码/配置/测试/策略中引用（25 个）**：`admission_v3_certificate`、`ai_audit`、`corporate_actions`、`daily_pnl`、`data_governance_signoff`、`data_technical_policy`、`dataset_readiness`、`equivalence_audit`、`evaluation_rule_board`、`execution_record`、`forward_session`、`instrument_catalog`、`instrument_macro_buckets`、`intent_snapshot`、`jk2bt_source_input_intraday`、`lockbox`、`portfolio_policy`、`release_manifest`、`review_outputs`、`strategy_card`、`strategy_data_requirements`、`strategy_profile`、`target_portfolio_intent`、`technical_evidence_set`、`trial_census`。
- **当前未被代码/配置/测试/策略引用（5 个，保留作设计/待启用契约）**：
  - `forward_eligibility_v2.schema.md`（已在 `schema/README.md` 索引）
  - `governance_evidence.schema.md`（已在 `schema/README.md` 索引）
  - `strategy_freeze_v2.schema.md`（已在 `schema/README.md` 索引）
  - `strategy_taxonomy.schema.md`（已在 `schema/README.md` 索引）
  - `instrument_master_v2.schema.md`（未被代码/测试及 `schema/README.md` 引用，待确认归档或补入索引）

## 策略 bundle 的边界

策略 bundle 可以声明数据需求、选择平台提供的通用因子并组合成策略信号，但不得连接数据源、读取未来数据、模拟成交、计算最终收益或修改准入状态。

平台依据 `data_requirements.yaml` 冻结数据快照，并向策略函数提供 `StrategyDataView`。策略不会收到完整未来价格面板。

Card 和 Profile 已从原来的 `strategy_cards/`、`config/strategy_profiles/` 迁移到策略 bundle；旧目录仅保留迁移说明，不是正式输入。
