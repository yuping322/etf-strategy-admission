# 测试设计

当前测试代码已覆盖核心契约、数据提供、策略 bundle、执行/会计、Review、Paper 和集成运行；新增行为先补 contract/fixture 测试，再进入真实数据验收。

## Unit

- Card/Registry/Profile/RuntimeSpec 冲突；
- Intent 主键、权重、PIT 和完整快照；
- ETF listing/delisting 和 clone group；
- Gate 三状态；
- 调仓差分、最小金额、交易单位；
- 停牌、涨跌停、跨境休市和价格陈旧；
- partial fill、拒单、现金保留；
- 成本组件；
- 目标权重、实际权重和漂移；
- NAV、费用和无杠杆恒等式；
- Decision fail closed；
- Paper 幂等和 hash conflict。

## Contract

- `analysis_v2` 固定 API；
- Strategy Card；
- TargetPortfolioIntent；
- ExecutionRecord；
- order/trade/holdings/cash/rebalance ledger；
- DailyPnL；
- Review Outputs；
- Manifest。

## Integration

- 两只 ETF、五个交易日的手算账户；
- 一个拒单和一个部分成交；
- 一个 clone 替换；
- 一个 RISK_OFF 切换现金替代品；
- standalone 与 portfolio；
- 某策略 DataBlocked 的 partial run；
- 历史 replay 与逐日 paper 一致；
- 首批七个 JK2BT 代表策略加一个 analysis_v2 基线的小型 fixture。

全量数据 smoke 不进入默认单元测试。
