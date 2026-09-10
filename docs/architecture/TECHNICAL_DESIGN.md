# 技术设计

> 当前文档同时描述已实现的 admission core 和待扩展的 ETF research 能力。真实数据技术 bundle 已接入并可验证；数据源治理签字、实盘连接和完整 JK2BT 迁移仍未完成。

## 1. 设计目标

构建一个资产语义明确、可复现、fail-closed 的 ETF 策略准入系统。新增策略只增加一个完整 bundle：

```text
strategies/<strategy_id>/
  strategy.yaml
  data_requirements.yaml
  profiles/
  etf_<name>.py
  fixtures/
  tests/
```

不得为每个策略复制 execution、accounting、review 或 runner。

## 2. 核心对象

### StrategyCard

不可变策略身份证，定义策略是什么、预期缺点、时间语义、风险和证据。

### RuntimeSpec

从 Card、Registry、Profile、Roster 和运行配置解析出的单一运行事实源。建议为 frozen dataclass。

### DecisionContext

```text
run_id
as_of_date
known_cutoff
decision_at
effective_from
calendar_id
data_snapshot_id
mode
```

### TargetPortfolioIntent

完整目标组合。详见 Schema。

### ExecutionScenario

固定定义执行时间、价格、费用、容量、最小交易和拒绝规则。

### ExecutionRecord

每个目标差分在一个场景中的请求、成交、费用和拒绝结果。

### PortfolioLedger

由 order、trade、holdings、cash 和 rebalance ledger 构成，可重建 DailyPnL。

### ReviewPacket

一组标准 Review Boards 和证据状态。

## 3. 单文件策略函数接口

```python
class StrategyEntrypoint(Protocol):
    def __call__(self, request: StrategyRequest) -> IntentBuildResult: ...
```

`IntentBuildResult` 包含：

```text
intents
observations
warnings
status/reason_codes
```

策略函数禁止：

- 读取未来收益；
- 读取 paper/live 结果调参；
- 模拟订单和成交；
- 计算正式净值；
- 修改 Card/Profile；
- 写运行状态。

正式运行中的 `StrategyDataView` 由核心创建并做 PIT 截断。它只包含 `as_of_date` 之前的行情和当日有效的 Instrument Master；策略函数不接收完整 provider frame，也不能自行重新连接数据源。

每个 bundle 的 `data_requirements.yaml` 声明逻辑数据集、字段、最小历史长度、通用因子版本和 known-at 规则。平台负责解析、冻结和记录 fingerprint；策略只负责使用视图和输出 Intent。

### Core 数据与 Strategy 数据

平台基础数据契约固定为 `etf_instrument_master` 和 `etf_market_daily`，用于执行、会计和基础 Review。策略可以在 `data_requirements.yaml` 中声明额外逻辑数据集；这些需求只改变该策略收到的 `StrategyDataView`，不改变执行和会计接口。

同一次运行只冻结一份 DataSnapshot。Provider 负责数据获取和标准化，admission core 负责 Catalog、fingerprint、PIT 和字段裁剪。新增策略只使用既有数据集时不需要修改 Provider；新增逻辑数据集必须同时有 Catalog 描述和 Provider loader，否则在运行前 fail closed。

## 4. RuntimeSpec 强校验

正式运行必须解决以下一致性：

- Registry ID/version 与 Card 一致；
- Card、Profile 和 Roster 引用一致；
- 策略函数声明的 intent type 为 `target_portfolio`；
- 宇宙、因子、Gate、权重和调仓定义 hash 与 Card 一致；
- execution model 在 Card 允许列表中；
- allocation 不超过风险预算；
- 数据源全部在 Catalog；
- lifecycle/decision/activation 状态允许本次 mode。
- 所有 Strategy/Profile 数据需求都能映射到 Data Catalog；未知数据集、空的必需数据集、缺失 `known_at` 或未来 `known_at` 行直接阻断。
- Instrument Master 的 `effective_from/effective_to`、上市和退市区间必须按 `as_of` 过滤后才能进入策略 View。

冲突时运行失败，不采用“优先级覆盖”。

## 5. Intent Validation

输出：

```text
target_portfolio_intent.parquet
intent_rejections.parquet
intent_validation_summary.json
```

硬错误：

- 主键重复；
- 版本不一致；
- 时间泄漏；
- 权重越界或合计超限；
- 未知 ETF/资产类型；
- ETF 尚未上市或已经退市；
- intent snapshot 不完整；
- 未批准 Gate/Profile；
- 非法杠杆或 short。

软警告：

- 现金过高；
- 目标数量异常；
- clone group 重复；
- 单袖套集中；
- 数据源 WARN；
- 与上一目标组合变化异常。

## 6. Execution

### 输入

```text
validated intent
previous holdings/cash
market bars
instrument master
execution scenario
```

### 步骤

1. 将目标权重转换为目标金额；
2. 与当前市值比较生成理想交易；
3. 应用调仓阈值；
4. 应用最小金额和交易单位；
5. 检查交易日、停牌、价格、涨跌停和产品状态；
6. 应用 ADV/容量限制；
7. 计算成交股数和成交价格；
8. 计算费用、滑点、冲击和溢价成本；
9. 更新现金和持仓；
10. 保存拒绝、部分成交和目标偏差。

### 场景隔离

每个 scenario 拥有独立账户状态，不能共用成交或资金。Primary scenario 用于正式 decision，其他只做敏感性评估。

## 7. Target-weight Accounting

会计以真实持仓连续演化，不按 `hold_days` 创建 tranche。

每日顺序：

```text
前日持仓
-> 当日价格变动
-> 公司/基金事件
-> 调仓前 NAV
-> 订单与成交
-> 费用
-> 调仓后持仓和现金
-> 当日 NAV/PnL
```

保留两种权重：

```text
target_weight
actual_weight
```

并计算：

```text
weight_drift = actual_weight - latest_target_weight
tracking_to_target
unfilled_target_weight
cash_residual
```

## 8. Review

### 单策略

- 年化收益、波动、Sharpe、Sortino、Calmar；
- 最大回撤、恢复期、最差日/月；
- turnover、cost drag、capacity、fill ratio；
- active/cash exposure；
- 去掉最好年份、最好月份、最好 5/10 天；
- ETF 和底层指数收益集中度。

### ETF 专属

- 跟踪指数和 clone group 集中度；
- 袖套、国家、币种、行业和底层资产暴露；
- 折溢价、跟踪误差、AUM/ADV 变化；
- 跨境休市和价格陈旧影响；
- 同指数替换敏感性；
- 宽基与行业分别评估。

### 稳定性

- research/validation/lockbox/forward；
- rolling 20/60/120；
- regime split；
- 参数邻域；
- rebalance/cost/capacity scenarios；
- trial census、FDR/PBO/DSR evidence status。

### 组合

- PnL correlation；
- drawdown correlation；
- same-crash ratio；
- ETF-level、index-level、sleeve-level weight overlap；
- leave-one-out；
- add-one marginal contribution。

组合只做确定性已声明权重评估，不在 lockbox 上搜索最优权重。

## 9. Decision

决策顺序：

1. Card/Registry/Runtime 是否一致；
2. 数据、PIT 和 instrument history 是否有效；
3. Intent、Execution、Accounting 是否有效；
4. 容量、成本和目标偏差是否超过硬限制；
5. Validation/Lockbox 是否满足版本化规则；
6. 收益是否过度集中；
7. ETF clone/底层暴露是否伪分散；
8. 与现有组合的同亏和边际贡献；
9. Trial Census/过拟合证据；
10. Forward 证据。

对于声明了外部来源的策略，`evidence.equivalence_status` 是额外门槛：`pending` 只能
进入 `Watch`，`rejected` 为 `DataBlocked`，不会因收益、容量或 lockbox 指标良好而绕过。

输出仅为建议，不自动改变 lifecycle。

## 10. Periodic Review API

目标接口：

```python
evaluate_strategy(request: EvaluationRequest) -> EvaluationRun
review_strategy_periodically(request: PeriodicReviewRequest) -> ReviewRun
```

Periodic Review 只读取冻结版本并追加新的 forward/paper 数据，不允许覆盖参数。

## 11. Paper 状态机

```text
T 日数据冻结
-> regime/activation
-> target intent
-> planned orders
-> session frozen
-> T+1 市场数据到齐
-> fills
-> ledger
-> daily pnl
-> deviation
```

要求：

- 相同 strategy/date/config 重跑幂等；
- hash 相同 no-op；
- hash 不同报冲突；
- 已冻结 Intent 不被后续数据覆盖；
- paper price 真实进入账本；
- replay 与真正 forward 使用不同 mode。

## 12. Run 和失败处理

共享日历、主数据或核心行情失败：全局 FAILED。

策略专属数据失败：对应策略 DATA_BLOCKED，其余可继续，整体 PARTIAL。

组合要求的 required 策略失败：不生成组合结论。

Paper 中共享数据失败：全局 allocation 归零；策略专属失败：该策略归零。

失败 run 保留 `run_status.json` 和已完成证据，但不发布为成功 run。

## 13. 安全边界

- 不接受任意外部 Python 在 production runner 中直接执行；
- 正式策略函数必须注册、固定版本并经过 fixture；
- 不读取个人绝对路径作为正式数据源；
- 不保存凭证；
- 不自动发送订单；
- 不允许收益指标覆盖工程 hard block。
