# Schema: Instrument Macro Buckets (`instrument_macro_buckets/1.0`)

配置文件位置：`config/instrument_macro_buckets.yaml`

与 `config/instrument_catalog.yaml` 保持 1:1 标的集合对齐，为准入 v3.0 的 G1（代理拼接）与 G2/G4（宏观桶穿透与反事实压力）提供唯一事实来源。

## 顶层字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `schema_version` | `str` | 是 | 固定为 `instrument_macro_buckets/1.0` |
| `instruments` | `mapping[str, object]` | 是 | 键为 `security_code`（如 `510300.SH`） |

## `instruments.<security_code>` 字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `macro_bucket` | `str` | 是 | 规范宏观桶名之一：`CN_LONG_BOND`、`CN_CASH_SHORT_BOND`、`GOLD`、`CN_EQUITY_BROAD`、`CN_EQUITY_SMALL`、`CN_EQUITY_SECTOR`、`US_CROSS_BORDER`、`EX_US_CROSS_BORDER`、`COMMODITY_NON_GOLD`、`OTHER` |
| `proxy_index_code` | `str` | 是 | 上市前向后拼接所用的代理指数或利率代码（如 `000300.SH`、`DR007`） |
| `proxy_index_name` | `str` | 是 | 代理指数可读名称 |
| `proxy_series_type` | `str` | 否 | 序列类型：`price`（默认，按比率计算收益）或 `annualized_rate_pct`（年化百分数利率，如 `DR007`，按 `rate / 100 / 252` 计算日收益） |
| `duration_years` | `float \| null` | 是 | 债券/货币 ETF 参考久期（年）；权益/商品为 `null` |
| `annual_drag_bps` | `float` | 是 | 拼接回溯时扣除的年化费率/跟踪拖累（bps） |

## 不变量

1. 所有 `config/instrument_catalog.yaml` 标的均须存在对应条目。
2. 当 `proxy_index_code` 为年化利率序列（如 `DR007`）时，必须显式设置 `proxy_series_type: annualized_rate_pct`。
3. `annual_drag_bps` 为有限非负数值；`release_integrity.py` 校验 `schema_version == "instrument_macro_buckets/1.0"`。
