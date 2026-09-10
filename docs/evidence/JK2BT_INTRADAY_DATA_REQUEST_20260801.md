# JK2BT 盘中源数据补件单（2026-08-01）

本文件是数据机器的明确输入规格，不是准入批准。源提取器已经支持 raw-minute
Parquet、按源频率重采样和 fail-closed 覆盖检查；下表所列数据缺失时，不能用日线、
空表或复制价格替代。

| 源策略 | 源频率 | 源池标的数 | 当前可用盘中覆盖 | 需要补齐 |
|---|---:|---:|---:|---|
| 16 RSRS | 60m API（源代码另有 09:30/13:00 事件） | 12 | 4/12（000300、510050、510300、510500） | 全池 12 只，至少保留可重建 60m 与事件时点的原始 bars |
| 85 BBI | 30m | 34 | 8/34（QuantsPlaybook ETF+index 原始表） | 全池 34 只，覆盖 BBI 3/6/12/24 及 09:30/11:15 调用时点 |
| 21 行业轮动 | 30m | 43 | 8/43（QuantsPlaybook ETF+index 原始表） | 全池 43 只，覆盖 BBI 21/34/55/89 及 11:15 调用时点 |

## 逐标的补件清单

以下是当前源代码解析出的 canonical `XSHG/XSHE` 标识。数据供应方必须覆盖整组，不能只补 ETF 交易标的而遗漏源策略读取的指数或基准。

### 16 RSRS（60m）

```text
000300.XSHG 159915.XSHE 159928.XSHE 161005.XSHE 161903.XSHE
162605.XSHE 162703.XSHE 163415.XSHE 510050.XSHG 510300.XSHG
510500.XSHG 510880.XSHG
```

### 85 BBI（30m）

```text
000001.XSHE 000001.XSHG 000002.XSHE 000010.XSHG 000015.XSHG
000016.XSHG 000300.XSHG 000688.XSHG 000852.XSHG 000905.XSHG
159901.XSHE 159902.XSHE 159905.XSHE 159915.XSHE 159949.XSHE
159966.XSHE 159967.XSHE 399001.XSHE 399006.XSHE 399295.XSHE
399324.XSHE 399632.XSHE 399673.XSHE 399905.XSHE 399958.XSHE
510050.XSHG 510180.XSHG 510300.XSHG 510500.XSHG 510880.XSHG
512100.XSHG 588000.XSHG 601211.XSHG 603177.XSHG
```

### 21 行业轮动（30m）

```text
000001.XSHG 000300.XSHG 000688.XSHG 000813.XSHG 000827.XSHG
000852.XSHG 000905.XSHG 000922.XSHG 000986.XSHG 000987.XSHG
000989.XSHG 000991.XSHG 000993.XSHG 000995.XSHG 159611.XSHE
159825.XSHE 159841.XSHE 159928.XSHE 159944.XSHE 399001.XSHE
399006.XSHE 399440.XSHE 399814.XSHE 399967.XSHE 399971.XSHE
399975.XSHE 399986.XSHE 399995.XSHE 399997.XSHE 510300.XSHG
511880.XSHG 512170.XSHG 512480.XSHG 512660.XSHG 512690.XSHG
512800.XSHG 512980.XSHG 515080.XSHG 515210.XSHG 515220.XSHG
516070.XSHG 516120.XSHG 516970.XSHG
```

当前已有的技术输入：

- `var/evidence/jk2bt_source_input_qp_raw_intraday_etf_index_8codes_20260801/`
  是 QuantsPlaybook ETF/index 原始分钟表的 8 标的合并输入，仅用于覆盖诊断；
- `var/evidence/jk2bt_source_input_bbi85_full_20260801/` 和
  `var/evidence/jk2bt_source_input_industry21_full_20260801/` 已覆盖完整日线源池，
  但不能满足盘中频率；
- `var/evidence/jk2bt_source_signals_rsrs16_daily_frequency_preflight_v2_20260801/`、
  `jk2bt_source_signals_bbi85_full_daily_v4_20260801/` 和
  `jk2bt_source_signals_industry21_full_daily_frequency_preflight_v1_20260801/`
  已分别证明日线输入会被阻断。

数据表至少需要以下字段：

```text
trade_date, security_code, open, high, low, close, volume, amount
```

`trade_date` 必须带真实盘中时间并声明时区；不得把缺失 bar 前向填充为成交价。数据机器
还需附来源、授权、抓取时间、复权口径、PIT/交易日规则和每标的行数/日期范围，之后运行：

```bash
uv run python scripts/build_jk2bt_source_intraday_input.py \
  --source-table /data/jk2bt/etf_minute_price.parquet \
  --source-table /data/jk2bt/index_minute_price.parquet \
  --output /data/jk2bt/source_input_full \
  --start 2018-01-01 --end 2026-07-31 \
  --timezone Asia/Shanghai \
  --adjustment qfq \
  --pit-rule known_at_trade_time \
  --authorization-ref DATA-GOV-<ticket> \
  --captured-at 2026-08-01T00:00:00+08:00
```

`source_input_manifest.json` 现在会固定记录 `timezone`、`adjustment`、`pit_rule`、
`authorization_ref` 和 `captured_at`。若授权引用仍为默认 `pending`，manifest 会明确标记
`source_metadata_status=pending`，后续治理门禁必须继续 fail closed。

只在输入 manifest 显示全池覆盖后，才允许分别用 `extract_jk2bt_source_signals.py`
运行 16/85/21；运行结果仍需独立完成 source intent equivalence、成本、容量和人工复核。
