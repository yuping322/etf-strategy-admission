# 策略生命周期与定期复评

## 1. 状态机

```mermaid
stateDiagram-v2
    [*] --> draft
    draft --> registered
    registered --> import_validation
    import_validation --> rejected
    import_validation --> admission_validated
    admission_validated --> paper
    paper --> shadow
    shadow --> small_live
    small_live --> scale
    paper --> degrade
    shadow --> degrade
    small_live --> degrade
    scale --> degrade
    degrade --> retired
    rejected --> [*]
    retired --> [*]
```

`DataBlocked` 是评估结果，不自动改变 lifecycle status。解除 blocker 后可以用相同冻结版本重新评估。

## 2. Draft

策略仍在 `analysis_v2` 或外部研究项目开发，可以改变因子、池和参数。本项目不保存失败代码，但要求最终迁入时提供 Trial Census。

## 3. Registered

已创建 Strategy Card，身份、假设、缺点、数据和版本明确，但尚未通过迁入验证。

## 4. Import Validation

检查：

- Card、参数和外部 manifest；
- 外部 Intent 与本地 builder 重建差异；
- PIT；
- ETF 主数据和上市历史；
- trial census 完整性；
- 外部参考 PnL 与统一会计 PnL 差异归因。

外部收益只做对照，不能成为正式准入收益。

## 5. Admission Validated

要求至少具备：

- research/validation/lockbox；
- 多执行和成本场景；
- 容量和可交易性；
- ETF 克隆和底层暴露；
- Regime/Gate 评审；
- 与已有组合的同亏和边际贡献；
- 完整不可变 run。

`admission_validated` 表示证据链合格，不等于 production。

## 6. Paper/Shadow/Small Live/Scale

- Paper：模拟订单和成交进入正式 paper 账本。
- Shadow：持续生成信号与执行证据，但不分配生产风险资本。
- Small Live：显式批准的小资金阶段。
- Scale：在容量、执行和衰减监控通过后扩大。

每次升级都需要批准记录，不能由 Decision 自动完成。

## 7. Degrade/Retired

触发原因包括：

- 数据源失效；
- PIT 规则被推翻；
- 跟踪指数或产品结构发生重大改变；
- forward 收益持续衰减；
- 成本、容量或溢价恶化；
- 与其他策略高度重叠；
- 风险预算或回撤超限；
- 策略不再可维护。

Retired 版本保留历史证据，不删除、不覆盖。

## 8. 定期评估节奏

### 每日

- 数据新鲜度与 PIT；
- ETF 上市、停牌和基金状态；
- Intent、订单和成交差异；
- hard block 与 activation；
- paper 幂等和账本平衡。

每日不自动 Promote。

### 每周

- 成交率、滑点、容量；
- 调仓偏离和换手；
- 现金残留；
- 信号覆盖和候选池异常；
- clone group 替换异常。

### 每月

- 20/60/120 日 forward 表现；
- 回撤和同亏；
- Regime 适配；
- 收益和 ETF 集中度；
- 风格/袖套漂移；
- 与组合的边际贡献；
- Continue/Watch/Degrade 建议。

### 每季度或累计足够 session

- 完整 longitudinal review；
- 与原 validation/lockbox 的偏差；
- 现实执行与研究假设差异；
- 生命周期升级、降级或退休建议。

## 9. 版本规则

以下变化必须新版本重新准入：

- Universe 或 ETF 分类语义；
- 因子公式、窗口、标准化和组合权重；
- Gate；
- Top-K、袖套上限、权重算法；
- 调仓频率或触发条件；
- 执行时点；
- 拒单后重分配；
- 风险覆盖逻辑。

只改变回测日期、输出目录或新增执行压力场景，不改变策略版本。

