# Strategy Data Requirements Schema 1.0

## 1. 作用

`data_requirements.yaml` 是策略 bundle 声明输入数据的唯一登记源。平台在运行前解析、校验并将原文 hash 写入运行产物；策略不得绕过该声明连接数据源。

## 2. 必需字段

```yaml
schema_version: strategy_data_requirements/1.0
strategy_id: string
strategy_version: string
datasets:
  - logical_name: string
    fields: [string]
    required: bool
    min_history_sessions: int          # etf_market_daily 可选，默认 0
    known_at_policy: string
factors: []                            # analysis_v2 中已登记的通用因子引用
pit:
  allow_future_rows: bool
  require_effective_interval: bool
```

## 3. 不变量

- `strategy_id` 和 `strategy_version` 必须与 Card、Registry key 一致；
- `logical_name` 必须对应平台 Data Catalog 中的逻辑数据集；
- `fields` 只能声明该逻辑数据集的字段，必需字段缺失时运行阻断；
- `min_history_sessions` 不得为负，历史不足时运行阻断；
- `pit.allow_future_rows` 必须为 `false`；策略只收到核心创建的 PIT-bounded `StrategyDataView`；
- `pit.require_effective_interval: true` 时，Instrument Master 必须包含上市历史；
- `known_at_policy` 必须能映射到平台已登记的时点规则；
- 必需数据集不存在或为空时必须阻断；数据需求不能通过空表“满足”；
- 原文 canonical hash、数据快照 fingerprint 和 strategy entrypoint 必须进入 RuntimeSpec/manifest；
- 修改数据集、字段、历史长度、因子版本或 PIT 规则必须升级 strategy version 或 data requirements version。

## 4. 失败语义

数据需求加载失败、身份不匹配、字段缺失、历史不足或 PIT 条件不满足时，运行必须 fail-closed；不得用空值、零值或未来数据补齐，也不得发布为完成的 immutable run。
