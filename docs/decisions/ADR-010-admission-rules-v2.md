# ADR-010：ETF Admission Rules v2

## 决定

ETF v2 使用 Paper-first、绝对门槛加相对门槛的版本化 RuleSet。数据、PIT、产品身份、风险预算和会计错误直接 `DataBlocked`；经济证据不足或中间区间为 `Watch`。`Promote` 只表示系统建议进入 Paper，不改变生命周期。

所有阈值由 `etf_decision_rules/2.0` 编译为 `evaluation_rule_board`，Decision 不读取行情、Provider 或策略函数。

## 后果

同一 RuleSet hash、metrics version、Card/Profile/DataSnapshot 和期间会形成 evaluation freeze。Ruleset 变化必须产生新 immutable run；旧 v1 artifact 只读兼容。

