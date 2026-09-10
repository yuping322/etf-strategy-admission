# JK2BT 源侧信号提取与等价性诊断（2026-08-01）

## 结果

已在冻结的 Tencent qfq 日线输入上严格运行 JK2BT 源文件 `81 搞市场最靓的仔！指数ETF动量轮动策略-2.txt`，并捕获源代码对 `order_target_value`/`order_value` 的调用。当前 canonical 产物使用已提交并锁定的 source runner revision `2b56746314b998f32c01e8fcc1209cac75556a73`；旧兼容桥接产物仅保留为 BLOCK 诊断。逐策略结果见 [提取尝试清单](JK2BT_SOURCE_SIGNAL_ATTEMPTS_20260801.md)。

- 源运行窗口：2018-01-02 至 2026-07-31；
- 输入快照：`source_input.parquet`，24,144 行，SHA256 `5e11574772bf6f0b3fe00a07b8aed7e55aaf95bf79660e265ee3dfa3fc7fa82e`；
- 捕获调用：355 次，其中正向买入信号 178 个独立日期/标的键；
- 运行 NAV 长度：1,613；
- 源 runner 的 PnL 为 0，不作为任何收益证据，因为其订单执行实现存在缺陷。

可重复工具（仅用于外部源证据提取，不进入 admission runtime；当前已强制所有行情 loader 使用冻结 Parquet）：

`scripts/extract_jk2bt_source_signals.py`

输出：

`var/evidence/jk2bt_source_signals_classic_81_locked_full_v3_20260801/source_signals.json`

## 当前等价性结论

把严格全周期 178 个源侧正向买入信号与 admission 的 `etf_momentum_classic` 当前 intent（1,863 个正向目标键）比较，得到不可通过的诊断报告：

`var/evidence/jk2bt_source_signals_classic_81_locked_full_v3_20260801/equivalence_report.json`

| 指标 | 结果 |
|---|---:|
| precision | 0.0010735 |
| recall | 0.0112360 |
| Jaccard | 0.0009809 |
| intersection | 2 |
| status | `BLOCK` |

这不是收益问题，而是源实现与当前 admission bundle 尚未形成同一语义契约：源代码使用 11 只 ETF、切换时只产生订单事件；当前 admission profile 使用目录池并逐日生成目标组合。不能把该报告改写成 `candidate` 或修改 Card 状态来绕过差异。

### 严格短窗复核

在修复当前价桥接、冻结 ETF loader 和 `get_trades` 后，2024Q1 短窗严格源运行成功：

- `execution_status=PASS`，21 次订单调用，11 个正向目标值信号，0 条运行错误；
- source export：`var/evidence/jk2bt_source_signals_classic_81_strict_q1_20260801/source_signals.json`；
- normalized expected：`var/evidence/jk2bt_source_signals_classic_81_strict_q1_20260801/expected_source_signals.csv`；
- 与同窗口 admission classic intent 的 immutable 对照仍为 `BLOCK`：expected 11、actual 52、intersection 0、precision/recall/Jaccard 均为 0。

这证明严格提取设施本身已能工作，同时证明当前 source/admission 语义差异是真实的，而不是旧 runner 的零收益或兼容脚本错误造成的。

## 源 runner 缺陷与当前修复状态

原始工作树发现以下缺陷：

1. `jk2bt.core.runner` 与 `strategy_wrapper` 各自维护当前策略指针，导致 `run_daily`/`run_weekly`/`run_monthly` 在原始批运行中没有注册；
2. `run_jq_strategy` 的正式日线循环将 ETF 代码送入股票数据加载器，导致原始批运行大面积缺数和零收益占位文件；
3. 全局 `log` 代理缺少 `warning` 方法，源策略的缺数分支会记录定时器异常；
4. `order_target_value` 转发为 `strategy.order_value`，不能正确表达卖出/目标市值，且零目标值被拒绝。

上述四项已在 JK2BT 工作树形成提交 `388d497a0fa9e24d244f5871a9a1f413ef8de587`，并以提交 `2b56746314b998f32c01e8fcc1209cac75556a73` 补充 `random` 全局兼容：当前策略指针改为桥接 wrapper、ETF 日线走 ETF loader、补充 `log.warning`、目标市值转发到 `order_target_value` 并允许零目标卖出。严格提取器另外将 `get_current_data`、`get_trades` 和行情 loader 桥接到冻结输入。已通过 `compileall` 和直接桥接 smoke test；JK2BT 全量测试仍因仓库既有测试文件 `tests/integration/test_strategy_validation.py:24` 的非法 `jk2bt..core.runner` 语法而无法收集，不能声称源仓库全量测试通过。

旧版 224 信号导出使用兼容桥接且运行日志含 `log.warning` 缺陷，仅用于历史诊断。当前严格全周期导出已记录 source runner hash、执行状态、错误样本和 fail-closed 行为；它证明源运行无错误，但 equivalence 仍 BLOCK。任何源侧 NAV/PnL 仍不得进入会计或准入判断。

## 后续必做

- 由 JK2BT 源仓库维护者审阅并锁定上述修复 commit；
- 明确 11 只源池与 admission universe 的映射，明确“订单事件”与“每日目标组合”的比较口径；
- 重新导出逐日持仓/目标权重后，再生成新的 source-equivalence 报告；
- 在 source-equivalence 通过、数据治理签字、lockbox、trial census 和 forward period 齐备前，策略保持 `pending`/`Watch`。

本证据包只证明“源信号可以被提取且当前实现不等价”，不证明策略收益、执行正确性或正式准入。
