# Strategy Bundles

每个 ETF 策略是一个独立、可版本化的 bundle。正式策略的 Card、单文件函数入口、Profile、数据需求和 fixture 放在同一个策略目录下；策略专属 contract tests 也可以随 bundle 放置，平台公共 contract tests 保留在顶层 `tests/`。

```text
strategies/<strategy_id>/
├── strategy.yaml
├── data_requirements.yaml
├── profiles/
├── pyproject.toml
├── etf_<name>.py                  # 唯一策略实现文件，公开 generate_intent
├── fixtures/
└── tests/
```

正式 bundle 同时保留两类 Profile：`fixture_v1` 只用于 deterministic contract tests，
`jk2bt_v1` 记录对应 JK2BT 来源脚本的参数并启用 source-specific signal branch；
`analysis_v2_v1` 用于验证 analysis_v2 的 plain trailing-return/low-vol 基线。没有
对应的 intraday/index/long-history 数据时，source profile 必须显式返回
`DATA_BLOCKED`，不能退化成 fixture 规则。

策略文件只能依赖 admission core 的稳定契约和平台提供的 PIT 数据视图。原始数据访问、通用因子和交易/会计逻辑不属于策略 bundle。入口函数返回 `IntentBuildResult`；公共 TargetPortfolioIntent 字段由 core 的 `make_target_portfolio()` 装配。
