# 外部机器运行 ETF 准入

> 兼容说明：本文描述旧 admission/official 流程。个人黄金 forward 不执行本文的
> 人工 sign-off 步骤；请使用 `config/data_sources.yaml`、
> `scripts/prepare_personal_forward.sh` 和 `tools/run_personal_forward_cron.sh`，由
> 自动技术 policy/AI audit 生成 EvidenceSet。

本项目不要求在准入机器上下载行情。可以在数据机器上准备一个 bundle，再把 bundle 和固定版本策略包复制到评估机器。

目录最小结构：

```text
data_bundle/
├── instrument_master.parquet
├── etf_market_daily.parquet
├── bundle_manifest.yaml             # required for locked external run
├── nav_iopv.parquet                 # 溢价/折价策略必需（NAV/IOPV）
└── benchmark_returns.parquet       # 可选，字段 benchmark_id/trade_date/benchmark_return
# source profile 可选：index_market_daily.parquet、etf_market_intraday.parquet、
# regime_daily.parquet、industry_membership.parquet、cross_border_calendar.parquet
# 以及 tracking_benchmark_returns.parquet、underlying_calendar.parquet
# full ETF review bundle 可额外包含 NAV/IOPV 与 tracking benchmark；nav_iopv 的 iopv
# 为空时只代表有 NAV review，不代表有盘中 IOPV。
```

数据机器生成不可变 bundle manifest：

```bash
uv run etf-admission data-bundle-lock \
  --root /data/etf_bundle \
  --source-provider analysis_v2 \
  --source-version 2.0.1
uv run etf-admission data-bundle-verify --root /data/etf_bundle
```

旧 official 流程可以将责任人签核绑定到 bundle manifest hash；个人 paper forward
不需要该步骤，改由技术校验自动生成 `data_technical_policy/1.0`。本项目不替
付费供应商判断商业授权，`config/data_sources.yaml` 只声明 adapter 和端点，
凭据必须留在数据机的 secret store。

```bash
uv run etf-admission data-governance-signoff \
  --bundle-root /data/etf_bundle \
  --root /data/governance_signoffs \
  --data-approver '<data-owner>' \
  --quality-approver '<quality-owner>' \
  --authorization-reference 'DATA-GOV-<ticket>' \
  --pit-statement 'known_at_trade_time' \
  --purpose 'ETF admission review' \
  --effective-at '2026-08-01T00:00:00+08:00'
```

该 legacy 命令不会影响个人 forward；bundle manifest 校验失败时仍直接阻断。

如果数据机器安装了锁定的 `analysis_v2` wheel，可以直接按范围导出，不必把整套
研究缓存复制到评估机：

```bash
uv run etf-admission data-bundle-export \
  --analysis-v2-lock dependency/analysis_v2.lock.yaml \
  --start 2015-01-01 --end 2026-12-31 \
  --dataset etf_nav_iopv \
  --dataset index_market_daily \
  --dataset etf_market_intraday \
  --output-root /data/etf_bundle
```

导出命令只创建新目录；目标目录存在时失败，避免改变已经被 run manifest 引用的
数据字节。显式请求的可选数据表如果 provider 没有 loader 或返回空数据，导出会
直接失败，不会静默生成一个缺表 bundle；未请求的数据表则不写入，策略的
`required_datasets` 仍会在评估前 fail closed。

若数据机器暂时没有 `analysis_v2` 的可发布数据 loader，可用仓库附带的 Tencent
日线导出工具生成一个可审计的外部 bundle（该工具只在数据机器运行，准入机不联网）：

```bash
uv run python scripts/fetch_tencent_etf_bundle.py \
  --output /data/etf_bundle/etf_real_tencent_20260731 \
  --start 2018-01-01 --end 2026-07-31
uv run etf-admission data-bundle-lock \
  --root /data/etf_bundle/etf_real_tencent_20260731 \
  --source-provider tencent_fqkline \
  --source-version 20260731/qfq-day+regime-csi300-sma200-v1+nav-eastmoney-v2+tracking-index-v1 \
  --bundle-id etf_real_tencent_20260731
uv run etf-admission data-bundle-verify \
  --root /data/etf_bundle/etf_real_tencent_20260731
```

导出工具使用固定的七只 `analysis_v2` momentum ETF 和沪深 300 基准，并生成仅供
Review 使用的 `regime_daily`、Eastmoney NAV 和 tracking benchmark（规则/来源版本见
ADR-004、ADR-005）；这些字段不进入策略信号。工具拒绝覆盖
已有非空目录；个人模式会自动检查 manifest、PIT 和 known_at，商业授权仍按付费
供应商合同执行。

如果 source profile 需要 30 分钟数据，也可以在数据机器上把 JK2BT
QuantsPlaybook 的 1 分钟 ETF parquet 重采样成独立的 30m bundle：

```bash
uv run python scripts/build_jk2bt_intraday_bundle.py \
  --base-bundle /data/etf_bundle/etf_real_tencent_full_v5_index \
  --source-table /data/jk2bt/etf_minute_price.parquet \
  --output /data/etf_bundle/etf_real_jk2bt_intraday \
  --start 2018-01-01 --end 2024-06-28 \
  --bundle-id etf_real_jk2bt_intraday
uv run etf-admission data-bundle-verify \
  --root /data/etf_bundle/etf_real_jk2bt_intraday
```

该脚本只复制 base bundle 并新增 `etf_market_intraday`，拒绝覆盖非空目录；重采样
规则固定为 09:30/13:00 session 对齐、每 30 分钟取最后一个 1 分钟 close。源数据覆盖
不足或授权未确认时，结果只能作为技术验证输入，不能提升准入状态。

如果要直接运行 JK2BT 源文件（而不是 admission bundle），应保留 raw-minute 时间戳，
让源提取器按源文件声明的频率加载；该输入同样拒绝覆盖已有目录：

```bash
uv run python scripts/build_jk2bt_source_intraday_input.py \
  --source-table /data/jk2bt/etf_minute_price.parquet \
  --source-table /data/jk2bt/index_minute_price.parquet \
  --output /data/jk2bt/source_input_16 \
  --start 2018-01-01 --end 2026-07-31 \
  --codes 510050.SH 159928.SZ 510300.SH 510500.SH \
  --timezone Asia/Shanghai \
  --adjustment qfq \
  --pit-rule known_at_trade_time \
  --authorization-ref DATA-GOV-<ticket> \
  --captured-at 2026-08-01T00:00:00+08:00
```

The resulting `source_input_manifest.json` records timezone, adjustment, PIT rule,
authorization reference and capture time. A default `authorization_ref=pending` keeps
the metadata status pending and cannot satisfy the governance gate.

```bash
PYTHONHASHSEED=0 uv run python scripts/extract_jk2bt_source_signals.py \
  --source-root /data/jk2bt-main \
  --strategy-file "/data/jk2bt-main/strategies/16 动量ETF轮动RSRS择时-升级.txt" \
  --input /data/jk2bt/source_input_16/source_input.parquet \
  --output /data/jk2bt/evidence/rsrs16/source_signals.json \
  --strategy-id jk2bt_rsrs16 \
  --start 2018-01-01 --end 2026-07-31 --frequency 60m
```

提取器会核验 active source frequency、runner frequency、请求代码是否全部存在且每只
都有盘中 bars；任何缺失都会写入 immutable `BLOCK` JSON，不会使用日线冒充盘中数据。

`instrument_master` 和 `etf_market_daily` 是 admission platform 的 Core 数据，所有策略共用；策略额外数据按其 `data_requirements.yaml` 声明，由 Catalog/Provider 按逻辑数据集加载。只使用已有 Core 数据集的新策略不需要新增平台数据接口；声明了新必需数据集但 bundle 未提供时，运行会 fail closed。

运行：

```bash
uv run etf-admission evaluate \
  --config config/admission.jk2bt.example.yaml \
  --parquet-root /data/etf_bundle \
  --require-bundle-manifest
```

如果需要在同一输入上重新跑一次，必须显式给出新的不可变 run id；已有 run
不会被覆盖：

```bash
uv run etf-admission evaluate \
  --config config/admission.analysis_v2.tencent.yaml \
  --run-id analysis_v2_momentum_return_tencent_rerun_20260731 \
  --parquet-root /data/etf_bundle/etf_real_tencent_20260731 \
  --require-bundle-manifest
```

必需字段和最小历史由每个策略 bundle 的 `data_requirements.yaml` 决定，运行前会写入 `data_requirements_validation.json`；失败即阻断，不会用 0 或空值填充。

若使用 analysis_v2 发布物：

```bash
uv run etf-admission dependency-verify --lock dependency/analysis_v2.lock.yaml
uv run etf-admission evaluate \
  --config config/admission.example.yaml \
  --analysis-v2 \
  --analysis-v2-lock dependency/analysis_v2.lock.yaml
```

当前仓库的 `analysis_v2.lock.yaml` 已锁定 clean wheel 的版本、SHA256、API contract
和 source commit。部署机必须安装同一 wheel；未安装或 hash/version 不匹配时命令必须失败。

锁文件可由已审核 wheel 生成（不会安装 wheel）：

```bash
uv run etf-admission dependency-lock \
  --artifact /release/analysis_v2-<version>-py3-none-any.whl \
  --output dependency/analysis_v2.lock.yaml
uv run etf-admission dependency-verify --lock dependency/analysis_v2.lock.yaml \
  --artifact /release/analysis_v2-<version>-py3-none-any.whl
```

若使用独立策略 wheels，还需验收 registry lock：

```bash
uv run etf-admission registry-verify --installed \
  --lock dependency/strategy_registry.lock.yaml
```

发布目录还必须先通过 strategy wheel hash：

```bash
uv run etf-admission strategy-wheel-verify \
  --wheel-dir /release/etf-strategies \
  --lock dependency/strategy_wheels.lock.yaml
```

JK2BT 规则参考文件不复制进运行包。源项目机器可执行：

```bash
uv run etf-admission evidence-verify \
  --manifest dependency/jk2bt_strategy_sources.yaml \
  --source-root /path/to/jk2bt-main
```

该命令只验证源文件存在且 SHA256 未漂移；`equivalence_status: pending` 仍需人工/外部
回测逐项确认。
