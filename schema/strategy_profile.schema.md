# Strategy Profile Schema `etf_strategy_profile/1.0`

Profile 是 Card 的可发布参数实例，必须随策略 bundle 版本化。它不能改写执行、会计或准入规则。

必需字段：

- `schema_version`
- `strategy_id`、`strategy_version`、`profile_id`
- `universe`
- `signal`
- `rebalance`
- `risk_budget`
- `execution_policy`

可选字段：

- `required_datasets`: source profile 额外依赖的逻辑数据集。缺失时运行前 fail closed；短历史 warm-up 应返回 `NO_SIGNAL`，不能用未来数据补齐。
- `required_history_sessions`: 按逻辑数据集声明 profile 算法真正需要的历史长度；缺失或不足时运行前 fail closed，不以通用 manifest 的较短最小历史替代。

运行前还会检查 Profile 声明的数据集是否存在于 `config/data_catalog.yaml`；未知逻辑数据集不会被策略函数隐式加载。

Profile 合并顺序是：Card 的 `signal_definition` → Profile 的 `signal` → Profile 的 `rebalance`。Profile 不得覆盖 Card 的 execution model 和 hard blocks。
