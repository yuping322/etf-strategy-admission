# ETF Instrument Master 2.0

在 v1 上增加：

```text
product_type: domestic_equity | bond | money | commodity | cross_border | reit
cross_border: bool
underlying_market_id
currency
tracking_index_status: required | not_applicable
```

v2 run 必须在 manifest 标记 `etf_instrument_master/2.0`。旧 bundle 只能通过
显式 legacy upgrade adapter 重放，不会覆盖旧 run。

