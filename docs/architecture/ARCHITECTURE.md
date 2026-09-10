# 总体架构

> 目标架构。当前实现范围以 `CURRENT_STATE.md` 为准。

## 1. 总体数据流

```mermaid
flowchart TD
    X[External ETF Research Package] --> A[Bundle Import Validation]
    A --> B[Strategy Bundle + Registry Lock]
    B --> C[Immutable RuntimeSpec]
    C --> D[Data Catalog + PIT Snapshot]
    D --> E[Formal Strategy Function]
    E --> F[TargetPortfolioIntent]
    F --> G[Schema + PIT Validation]
    G --> H[ETF Execution Scenarios]
    H --> I[Order/Trade/Holdings/Rebalance Ledger]
    I --> J[Daily Portfolio PnL]
    J --> K[Single Strategy Review]
    J --> L[Overlap and Clone Exposure]
    J --> M[Portfolio Marginal Review]
    K --> N[Decision Engine]
    L --> N
    M --> N
    N --> O[Admission Decision]
    O --> P[Paper/Shadow/Small Live]
    P --> Q[Longitudinal Review]
    Q --> R[Continue/Degrade/Kill/Retired]

    S[Market Data] --> T[Regime Snapshot]
    T --> U[Activation Policy]
    O --> U
    V[Approved Profiles] --> U
    U --> W[Activation Plan]
    W --> E
```

## 2. 核心模块边界

### Strategy Layer（外部策略 bundle）

职责：

- 声明数据需求并从平台提供的 PIT `StrategyDataView` 和通用因子构造目标组合；
- 输出解释字段；
- 不模拟成交；
- 不计算净值；
- 不判断自己是否通过。

每个策略的 Card、Profile、单文件策略函数、数据需求、fixture 和策略专属测试必须位于同一个 `strategies/<strategy_id>/` 目录。核心 `src/` 只依赖稳定 StrategyRequest/Intent/DataView 契约，不保存具体策略公式。

### Schema/PIT Layer

职责：

- 校验身份、字段、主键、ETF 代码和权重；
- 校验 `known_at <= decision_at < effective_from`；
- 校验 ETF 当时已上市、可被候选池识别；
- 生成 rejection，不静默 drop。

### Execution Layer

职责：

- 当前持仓与目标权重的差分；
- 调仓阈值和最小交易金额；
- 交易单位、停牌、涨跌停、流动性和容量；
- ETF 类型差异、折溢价和跨境交易日；
- 订单、成交、费用和拒绝原因。

### Accounting Layer

职责：

- 现金、持仓、市值、权重漂移；
- 调仓前后权重；
- 买卖费用、滑点和冲击；
- 分红、拆分和基金事件；
- 生成可重建的 Daily PnL。

### Review Layer

职责：

- 收益风险；
- 成本、容量和调仓敏感性；
- 宽基/行业/防御/分散袖套表现；
- 跟踪指数克隆、底层资产和同亏重叠；
- Gate、Regime、收益集中度、风格归因；
- 组合边际贡献。

### Decision Layer

职责：

- 只读取 Review artifacts；
- fail closed；
- 输出 reason codes；
- 不自动改变生命周期状态。

### Activation Layer

职责：

- 根据已批准状态、当前 Regime、数据健康和人工 kill switch 输出启停和倍率；
- 不搜索参数；
- 不启用未批准策略；
- 允许自动减仓，禁止自动扩仓。

## 3. 运行模式

### Import Validation

验证外部候选与本地正式 builder 的意图差异，不用于 production。

### Admission

完整执行 research/validation/lockbox、成本、容量、重叠和组合评估。

### Periodic Review

只追加新 forward 证据，禁止调参；输出 Continue/Watch/Degrade/Kill 建议。

### Paper

T 日冻结目标组合和订单计划，T+1 数据到齐后模拟成交并更新账本。

### Live Readiness

检查 broker 前置条件、现实成本、容量、降级和 kill switch。本项目第一阶段不实现真实路由。

## 4. 强制依赖顺序

```text
Card/Config
  -> RuntimeSpec
  -> DataSnapshot
  -> Intent
  -> Validation
  -> Execution
  -> Accounting
  -> Review
  -> Decision
  -> Activation
  -> Paper/Live
```

禁止：

- Review 直接读取原始行情重算另一套收益；
- Decision 读取行情或修改 review；
- Activation 改写 Card/Profile；
- Execution 回写原始 Intent；
- Strategy Function 读取未来收益或 paper 结果调参。

## 5. 状态分离

每个策略同时维护：

```text
engineering_status = PASS|WARN|DATA_BLOCKED|FAILED
admission_decision = Promote|Watch|DataBlocked|Reject|NotEvaluated
lifecycle_status = registered|import_validation|admission_validated|paper|shadow|small_live|scale|degrade|retired
activation_status = ENABLED|REDUCED|DISABLED|HARD_BLOCKED
```

四种状态不能相互替代。

## 6. 可复现性

每个 run 必须记录：

- 本项目 git SHA 和 dirty 状态；
- `analysis_v2` package/version/commit/wheel hash/API version；
- Strategy Card、Profile、Roster、配置和规则 hash；
- 数据源 URI、producer、schema、单位、时间范围和 fingerprint；
- Intent/Execution/Accounting/Review schema 版本；
- 全部警告、拒绝、降级和 partial failure；
- 全部输出 artifact hash。
