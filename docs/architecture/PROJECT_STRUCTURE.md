# 项目结构

本项目将 admission core 与策略 bundle 分离。新增策略应只增加或升级 `strategies/<strategy_id>/`，不修改 `src/etf_strategy_admission`。

```text
etf-strategy-admission/
├── src/etf_strategy_admission/           # 冻结的 admission core
│   ├── data/                             # Provider、Catalog、PIT StrategyDataView
│   ├── intent/                           # Intent schema/validation
│   ├── execution/                        # 通用 ETF 执行语义
│   ├── accounting/                       # 目标权重会计
│   ├── review/                           # 通用 Review boards
│   ├── decision/                         # 通用 fail-closed decision
│   ├── registry.py                       # 外部 bundle discovery
│   ├── runtime_spec.py                   # Card/Profile/数据需求运行快照
│   └── runner.py                         # 通用 application orchestration
├── strategies/
│   ├── <strategy_id>/                    # 一个策略的完整 bundle
│   │   ├── strategy.yaml                 # Card
│   │   ├── data_requirements.yaml        # 逻辑数据和因子需求
│   │   ├── profiles/                     # 已批准 Profile
│   │   ├── pyproject.toml                # 独立 wheel/entry point
│   │   ├── etf_<name>.py                 # 该策略唯一的 Python 实现文件
│   │   ├── fixtures/                     # 策略专属 fixture
│   │   └── tests/                        # 可选：策略专属 contract tests
├── config/
│   ├── admission*.yaml                   # 跨策略运行范围和执行场景
│   └── data_catalog.yaml                 # 平台逻辑数据目录
├── policies/                             # 未来外置的 Review/Decision/Activation 规则
├── schema/                               # 跨策略稳定 schema
├── dependency/                           # analysis_v2 固定依赖锁
├── docs/
├── tests/                                # core contract/integration tests
└── var/                                  # 不可变运行产物
```

## 策略 bundle 的边界

策略 bundle 可以声明数据需求、选择平台提供的通用因子并组合成策略信号，但不得连接数据源、读取未来数据、模拟成交、计算最终收益或修改准入状态。

平台依据 `data_requirements.yaml` 冻结数据快照，并向策略函数提供 `StrategyDataView`。策略不会收到完整未来价格面板。

Card 和 Profile 已从原来的 `strategy_cards/`、`config/strategy_profiles/` 迁移到策略 bundle；旧目录仅保留迁移说明，不是正式输入。
