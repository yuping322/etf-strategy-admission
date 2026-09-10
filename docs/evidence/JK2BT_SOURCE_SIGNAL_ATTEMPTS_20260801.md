# JK2BT 源信号提取尝试清单（2026-08-01）

本清单记录在同一份冻结输入
`var/evidence/jk2bt_source_signals_classic_81_20260801/source_input.parquet`
上对各源文件的提取结果。脚本现在强制把 stock/ETF loader 都指向该 Parquet，
并且遇到定时器异常、导入异常或零信号时 fail closed；源侧 NAV/PnL 不进入 admission 会计。

| 源文件/策略 | 产物 | 状态 | 观察 |
|---|---|---|---|
| 81 classic | `jk2bt_source_signals_classic_81_20260801/reproducible_source_signals.json` | `SUPERSEDED_DIAGNOSTIC` | 旧兼容桥接产物，224 个正向调用；运行日志含旧 `log.warning` 缺陷，等价性报告因此只能作为 BLOCK 诊断，不能作为通过证据 |
| 81 classic 严格短窗 | `jk2bt_source_signals_classic_81_strict_q1_20260801/source_signals.json` | `PASS`（源运行）/`BLOCK`（equivalence） | 2024Q1 冻结输入；21 次订单调用、11 个正向信号、0 个运行错误；与 admission intent 对照 precision/recall/Jaccard 均为 0 |
| 81 classic 严格全周期（锁定 runner、兼容层复跑） | `jk2bt_source_signals_classic_81_locked_full_v3_20260801/` | `PASS`（源运行）/`BLOCK`（equivalence） | 2018-01-02 至 2026-07-31；355 次捕获、178 个正向信号、0 个运行错误；与 admission intent 对照 precision 0.00107、recall 0.01124、Jaccard 0.00098；与 v2 指标一致，source revision `2b567463...` |
| 81 classic 严格重跑（旧尝试） | `jk2bt_source_signals_classic_81_strict_timeout_20260801/` | `NO_DURABLE_RESULT` | 兼容 current-data 桥接前的尝试，在源 runner 本地数据库初始化阶段长时间占用 CPU 后外部终止；没有 JSON 结果，不得解释为无信号 |
| 17 R²/EPO（完整源池、兼容层复跑） | `jk2bt_source_signals_epo17_locked_full_v9_20260801/` | `PASS`（源运行）/`BLOCK`（equivalence） | 补齐 13 只源池后，186 次捕获、110 个正向信号、0 条运行错误；与 admission `etf_epo_lowcorr` 对照 precision 0.1032、recall 0.1455、Jaccard 0.0643、weight MAE 0.6787；source revision `2b567463...` |
| 17 R²/EPO（缺源池的旧尝试） | `jk2bt_source_signals_epo17_v4_20260801/source_signals.json` | `BLOCK` | 输入缺少源策略 13 只 ETF，导致 88 条 `expected non-empty vector for x`；该产物仅作设施诊断 |
| 16 RSRS（完整历史、日线兼容） | `jk2bt_source_signals_rsrs16_strict_full_v2_20260801/source_signals.json` | `NO_SIGNAL` / 不可比 | 源环境已补齐 `pykalman`/Parquet；0 条运行错误但源策略依赖 09:30、13:00 盘中时点，日线兼容运行没有订单；正式 source equivalence 需要全源池分钟数据 |
| 16 RSRS（日线输入频率前置诊断） | `jk2bt_source_signals_rsrs16_daily_frequency_preflight_v2_20260801/source_signals.json` | `BLOCK` | 识别源文件 active `attribute_history(..., '60m', ...)`，即使 `.SH/.SZ` 与 `.XSHG/.XSHE` 别名匹配，也拒绝把 daily 输入运行成 60m；持久化 `source_intraday_frequency_required` |
| 16 RSRS（QuantsPlaybook 4 标的盘中输入诊断） | `jk2bt_source_signals_rsrs16_qp_partial_intraday_preflight_v1_20260801/source_signals.json` | `BLOCK` | 新增 raw-minute 输入构建器并以 `--frequency 60m` 运行前置检查；冻结输入只有 4 只 ETF，源池还缺 8 只，持久化 `source_input_codes_missing`，没有执行伪回测 |
| 16 RSRS（缺依赖的旧尝试） | `jk2bt_source_signals_rsrs16_v4_20260801/source_signals.json` | `BLOCK` | 源文件导入缺少 `pykalman`；该产物仅作设施诊断 |
| 76 溢价折价（严格全周期、兼容层复跑、seed=0） | `jk2bt_source_signals_premium76_strict_full_v14_locked_20260801/` | `PASS`（源运行）/`BLOCK`（equivalence） | 使用带 Eastmoney 单位净值的冻结输入；源运行 3,355 次捕获、3,150 个正向信号、0 条运行错误；与 admission premium intent（3,342 条）对照 precision 0.7388、recall 0.7838、Jaccard 0.6137、weight MAE 0.2405，未达到阈值；JSON 固定 `PYTHONHASHSEED=0`、source revision `2b567463...`、runner dirty=false |
| 76 溢价折价（旧诊断） | `jk2bt_source_signals_premium76_20260801/source_signals.run.log` | `SUPERSEDED_DIAGNOSTIC` | 旧兼容桥接缺少 NAV/金额/订单返回语义；仅保留用于说明设施演进，不得作为等价性证据 |
| 85 BBI 日线全池诊断 | `jk2bt_source_signals_bbi85_full_daily_v4_20260801/source_signals.json` | `BLOCK` | 已生成不可变 JSON；源文件声明 `g.unit=30m`，冻结输入为 daily，提取器在导入可选 JK2BT runtime 前 fail closed（`source_frequency_preflight_v1`）；不能把日线改跑成 30m 等价性 |
| 85 BBI 旧日线尝试 | `jk2bt_source_signals_bbi85_full_daily_v1_20260801/source_signals.json` | `BLOCK` | 旧兼容桥接继续执行后暴露 `BBI` 未定义和日期类型错误；仅作设施诊断，已由频率前置检查替代 |
| 21 行业轮动（日线全池频率前置诊断） | `jk2bt_source_signals_industry21_full_daily_frequency_preflight_v1_20260801/source_signals.json` | `BLOCK` | 已补齐 43 只源池的 Tencent 日线输入；源文件声明 `g.unit=30m`，提取器在 runtime 导入前直接阻断，要求完整盘中 bars |
| 21 行业轮动（旧尝试） | `jk2bt_source_signals_industry21_20260801/source_signals.json` | `SUPERSEDED_DIAGNOSTIC` | 旧兼容桥接的日期类型错误和无信号结果不再作为当前缺口判断 |

## 解释

这份清单把“源代码能加载”“技术运行完成”“源信号可与 admission intent 比较”分开。当前 81
号、17 号和 76 号策略已经形成通过级源运行导出，但三者与 admission intent 的行为等价性均为 BLOCK；
16 号、85/21 仍需完整源池和专用技术数据。提取器现已支持冻结 raw-minute 输入、按 runner frequency
加载和 BBI/get_bars 兼容，但会在源池覆盖不足时持久化 `BLOCK`；85 的日线输入现在会在可选 runtime
导入前直接阻断，避免把“依赖缺失”误读成策略无信号。必须统一源池、订单/目标组合语义，再逐策略生成
新的 immutable `expected_source_signals.csv`，不能只把源运行 PASS 当作等价性通过。

早期严格 BLOCK 产物记录的 source Git revision 为
`6e26aa8a445ee234bba582fb9858451645a9bfde`，且 `source_runner_worktree_dirty=true`；
当前锁定证据统一使用 source 仓库提交
`2b56746314b998f32c01e8fcc1209cac75556a73`，并记录 `source_runner_worktree_dirty=false`。
旧版本 equivalence 报告仍保留其各自输入 hash，不因 runner 提交而自动变成通过。

提取工具已增加 runner 文件 hash、source Git revision、runner 工作树 dirty 标记、冻结输入 hash、执行状态和错误样本；见
[`extract_jk2bt_source_signals.py`](../../scripts/extract_jk2bt_source_signals.py)。
只有 `execution_status=PASS` 的 JSON 才能交给
[`normalize_jk2bt_source_signals.py`](../../scripts/normalize_jk2bt_source_signals.py)；该步骤会拒绝 BLOCK/NO_SIGNAL、重复键和空正向信号。
