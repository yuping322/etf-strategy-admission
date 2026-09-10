# analysis_v2 集成边界

## 1. 依赖决策

采用：

```text
固定 analysis_v2 commit/wheel/hash
  -> 本地 bridge
  -> contract tests
  -> etf-strategy-admission 本地对象
```

禁止正式运行使用：

- `pip install -e ../analysis_v2`；
- 修改 `PYTHONPATH` 指向相邻工作树；
- import `analysis_v2` 私有模块；
- 读取未登记、未指纹化的相邻缓存路径。

## 2. analysis_v2 负责

- ETF 行情和主数据读取能力；
- ETF 因子与择时信号计算；
- 通用收益风险指标；
- walk-forward、FDR、PBO、过拟合和稳定性算法；
- 通用成本/冲击估计原语；
- 必要的目标权重回测参考实现。

## 3. 本项目负责

- Strategy Card、版本和生命周期；
- Data Catalog 与本次运行快照；
- PIT 发布规则和证据状态；
- 正式 Intent Schema；
- ETF ExecutionPolicy 的准入语义；
- 目标权重账户会计；
- Review、Decision、Activation 和 Paper；
- 依赖版本升级批准。

策略 bundle 不直接读取 `analysis_v2` 或数据源。它通过自己的
`data_requirements.yaml` 声明逻辑数据集、字段、历史长度和通用因子版本；平台解析声明、冻结 DataSnapshot，并以 PIT-bounded `StrategyDataView` 传入单文件策略函数。

可复用的因子实现归 `analysis_v2/factors/`；只服务于一个策略的信号组合和目标权重逻辑留在该策略 bundle。这样既保持平台数据口径统一，也避免在每个策略内复制行情/因子基础设施。

## 4. Bridge 第一版候选 API

```python
get_contract_info()
load_etf_instrument_master(...)
load_etf_market_panel(...)
load_analysis_v2_benchmark(...)
load_analysis_v2_dataset(...)
calculate_metrics(...)
estimate_market_impact(...)
walk_forward_evaluate(...)
evaluate_overfitting(...)
neutralize_exposures(...)
```

Bridge 必须把外部对象转换为本项目 dataclass/DataFrame Schema，不把外部类扩散到 runner。

当前实现已提供可选 `contract_info()`、`load_market_data()`、`factor_availability()`、
`load_analysis_v2_benchmark()`、`load_analysis_v2_dataset()` 和 `calculate_metrics()` bridge；
其中 benchmark/dataset 只调用锁定 release 明确暴露的公共 loader，缺失时返回空结果交给
bundle exporter fail closed，不猜测私有缓存路径。真实 wheel/hash 仍由 `dependency/analysis_v2.lock.yaml`
锁定后才允许 production admission。

数据获取能力仍归 `analysis_v2`；本项目的 `data/` 目录是准入侧网关，不是第二套数据源框架。平台固定的 Core 数据集与策略声明的数据集共用一次冻结快照，但通过不同 View 暴露：执行/会计读取 Core frame，策略函数只能读取其 `data_requirements.yaml` 声明的字段。新增策略若只使用既有数据集，不应改动 Provider；新增数据集必须有版本化 Catalog entry 和可验证的 Provider loader。

## 5. Contract tests

每次升级固定测试：

- import surface；
- package/API/version/hash；
- ETF 主数据字段和时点；
- 小型价格面板读取结果；
- 固定收益序列 metrics；
- 固定权重和成本场景；
- walk-forward 分段边界；
- FDR/PBO 固定 trial matrix。

新 wheel 必须经过：

```text
bridge contract tests
-> 固定 fixture run diff
-> 人工确认
-> 更新 lock
```

## 6. 数据依赖与代码依赖分离

固定 wheel 不包含正式市场数据。数据集通过 Data Catalog 声明：

```yaml
datasets:
  etf_market_daily:
    uri: /data/etf/daily
    producer: analysis_v2
    producer_version: 2.x
    schema_version: etf_market_daily/1.0
    fingerprint: sha256-or-manifest-id
```

即使代码版本不变，数据重新生成也必须产生新 fingerprint。
