# ETF Strategy Admission 协作规范

> **维护冻结声明（v3.0.0+）**：本仓库核心运行时（`src/etf_strategy_admission/`）已进入 **Bug-only 维护冻结期**。新增 ETF 策略、候选策略实验、组合叠加器（overlays）及调研/压测程序统一迁入 [`etf-strategy-lab`](https://github.com/yuping322/etf-strategy-lab)。

## 项目定位

本项目负责 ETF 策略准入裁判、组合回测/执行/会计内核、例行模拟盘（`COMBO A–R` 工作流与 `paper-state/*` 账本）以及生命周期管理。

- **策略插件来源**：通过 `entry_points`（`etf_strategy_admission.intent_builders`）与 `--installed-registry` 按 [`dependency/etf_strategy_lab.lock.yaml`](dependency/etf_strategy_lab.lock.yaml) 和 [`dependency/strategy_registry.lock.yaml`](dependency/strategy_registry.lock.yaml) 严格校验并装入 `etf-strategy-lab` 的已冻结策略。
- **数据过渡说明**：`scripts/{fetch_tencent_etf_bundle,update_tencent_etf_bundle,fetch_macro_datasets_akshare}.py` 为例行纸盘过渡期采集脚本，后续将统一并回 `quant-data-platform` (`qdata`)。

## 强制边界

1. 核心包 `src/etf_strategy_admission/` **不得**导入 `etf_strategy_lab`，也不得包含具体策略实现。
2. 策略模块只能构造 `TargetPortfolioIntent` 和观测字段；不得计算最终收益、扣成本、模拟成交或修改准入状态。
3. 不改动既有已钉锁的 `.github/workflows/paper-combo-*.yml`、`.github/workflows/paper-health.yml`、`paper-state/*` 或历史发布 tag。
4. 策略公式、池、Gate、参数、调仓、执行价变化必须增加版本。
5. Review 只能读取统一账本和 DailyPnL；Decision 只能读取 Review artifacts。
6. 数据、PIT、执行或会计硬错误不能被收益覆盖。
7. 不覆盖不可变 run，不以 `latest` 作为正式输入。

## 开发纪律

- 变更核心代码前后需同步 `docs/operations/CURRENT_STATE.md`。
- 保持依赖方向：L0 core/contracts/registry -> L1 admission/governance -> L2 backtest -> L3 runtime；独立 `etf-strategy-lab` 单向依赖本仓公开 API。
- 提交前须同时验证独立核心模式（无 `etf-strategy-lab`）与插件集成模式：
  - `pytest -q -m "not requires_strategy_lab"`
  - `ruff check src tests scripts tools`
  - `mypy src`
  - `PYTHONPATH=src python tools/release_integrity.py digests .`
  - `bash -n tools/*.sh`
  - 装入 `etf-strategy-lab` 后：`etf-admission registry-verify --installed --lock dependency/strategy_registry.lock.yaml` 与 `pytest -q -m requires_strategy_lab`。

## 文档规则

- `schema/` 定义字段和不变量；架构文档不得另写冲突的字段定义。
- `CURRENT_STATE.md` 只描述真实完成内容，不把目标状态写成已实现。
- 修改生命周期、交易时点、会计或准入门槛时必须增加 ADR。
