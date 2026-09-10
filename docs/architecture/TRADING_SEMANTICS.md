# ETF 交易语义

## 1. 五个对象必须分离

```text
TargetPortfolioIntent
    != OrderPlan
    != ExecutionRecord
    != HoldingsState
    != DailyPortfolioPnl
```

策略只能提交 Intent。执行和会计由公共模块完成。

## 2. 时间语义

每个决策至少包含：

```text
as_of_date       数据观察截止日期
known_at         最晚输入真正可知时间
decision_at      策略完成决策时间
effective_from   目标组合开始生效时间
execution_window 允许成交窗口
```

硬约束：

```text
known_at <= decision_at < execution_window.start
```

盘后数据无可靠发布时间时，使用保守 known-at；不得将日线日期直接等同于盘前可知。

## 3. TargetPortfolioIntent

一组相同 `strategy/version/decision_at/intent_id` 的行组成一个完整目标组合。

语义：

- 每行表示一只 ETF 的目标权重；
- 未出现但当前持有的 ETF 默认目标权重为 0，除非 Card 明确声明 partial intent；
- 风险资产、现金和现金替代品合计不得超过允许总暴露；
- Gate 的 exposure multiplier 在策略 Intent 装配之后由 core 的固定 Risk Overlay 应用；
- Intent 不包含成交价、收益和未来状态。

默认要求 full snapshot，禁止模糊的“只买 Top1，其余逻辑由执行器猜测”。

## 4. ETF 分类和袖套语义

一级袖套固定：

```text
broad_style
sector_theme
defensive
diversifier
```

每个 ETF 还必须登记：

- tracking index；
- clone group；
- asset sleeve；
- listing/delisting；
- exchange；
- domestic/cross-border；
- equity/bond/commodity/money；
- distribution/adjustment policy。

不同袖套可以使用不同评分模型，但组合后必须重新验证总风险预算。

## 5. 同指数和克隆 ETF

同一跟踪指数的多个 ETF 不是多个独立风险资产。

Universe 阶段应按以下顺序处理：

1. 确认当时已经上市；
2. 比较流动性、规模、费用和跟踪误差；
3. 在 clone group 内选择代表基金；
4. 保存替换原因；
5. Review 同时报告证券级和底层指数级集中度。

策略不得通过加入多个同指数 ETF 人为提高分散度。

## 6. 调仓语义

执行层输入：

```text
current_holdings
target_weights
cash
prices
execution_policy
```

先计算理想交易，再应用：

- weight drift threshold；
- turnover budget；
- minimum trade notional；
- lot size；
- max participation；
- max single ETF weight；
- max sleeve/underlying exposure；
- cash buffer。

拒单后的默认行为是保留现金和未完成目标，不自动把资金分配给其他 ETF。若允许重分配，必须由 Card 明确声明并单独压测。

## 7. Gate 语义

统一三状态：

```text
RISK_ON   允许按目标风险暴露运行
NEUTRAL   不扩大风险，可维持或按规则衰减
RISK_OFF  风险暴露降为指定倍率或切换防御资产
```

Gate 输出：

```text
gate_id/version
state
exposure_multiplier
effective_from
reason_codes
health_status
```

`KEEP` 不得既表示继续持仓又表示空仓时新开仓。

## 8. ETF 执行差异

执行策略按 ETF 类型声明能力，不假设全部一致：

- 股票 ETF：交易单位、涨跌停和常规交易日；
- 债券/货币 ETF：收益和现金替代语义；
- 黄金/商品 ETF：底层资产交易时段；
- 跨境 ETF：境内外节假日、价格陈旧、汇率和溢价；
- 特殊品种：申赎、T+0/T+1、停牌和基金事件。

第一版只支持 Card 明确声明且 ExecutionPolicy 已注册的品种。未知产品类型 fail closed。

## 9. 成本语义

费用必须拆分：

```text
commission
exchange/handling fee
slippage
market impact
premium_discount_cost
tax, if applicable
```

禁止先扣 all-in bps 后再次叠加相同组件。每个 execution scenario 必须声明成本是组件式还是总预算式。

## 10. 会计不变量

- `cash + positions market value = NAV`，容差内成立；
- 目标权重不等于实际权重；
- 实际权重来自真实/模拟成交后的持仓；
- 权重漂移由价格变化自然产生；
- 费用只在对应交易日扣除一次；
- 未成交资金留在现金；
- 无杠杆模式下总市值不得超过 NAV；
- Daily PnL 必须由前后 NAV、现金流和费用重建；
- 空仓日和数据缺失日必须区分；
- 不同 execution scenario 是独立反事实账户。
