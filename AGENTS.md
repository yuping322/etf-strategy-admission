# ETF Strategy Admission 协作规范

## 项目定位

本项目负责 ETF 策略准入、paper、复评、激活和生命周期管理。研究与通用计算能力来自固定版本 `analysis_v2`。

## 强制边界

1. 策略模块只能构造 `TargetPortfolioIntent` 和观测字段。
2. 策略模块不得计算最终收益、扣成本、模拟成交或修改准入状态。
3. 因子实现不得放在本项目；新增因子回到 `analysis_v2/factors/`。
4. 正式运行不得 editable import 相邻 `analysis_v2` 工作树。
5. 策略公式、池、Gate、参数、调仓、执行价变化必须增加版本。
6. Review 只能读取统一账本和 DailyPnL；Decision 只能读取 Review artifacts。
7. 数据、PIT、执行或会计硬错误不能被收益覆盖。
8. 不覆盖不可变 run，不以 `latest` 作为正式输入。

## 开发纪律

- 实现阶段已开启；写代码前后都要同步 `docs/operations/CURRENT_STATE.md` 和实施 Batch 状态。
- 每个模块先定义输入、输出、不变量和失败模式，再实现。
- 保持依赖方向：registry/builder -> intent -> execution -> accounting -> review -> decision -> activation。
- ETF 与股票共用治理契约，但不得复制股票专属 ST、印花税、固定持有期 tranche 假设。
- 所有关键规则必须有版本号和 contract tests。

## 文档规则

- `schema/` 定义字段和不变量；架构文档不得另写冲突的字段定义。
- `CURRENT_STATE.md` 只描述真实完成内容，不把目标状态写成已实现。
- 修改生命周期、交易时点、会计或准入门槛时必须增加 ADR。
