# JK2BT 原始输出证据清单（2026-08-01）

## 结论

本次核查的 JK2BT `20260331_095644` 输出不能作为策略信号等价性证据。六个目标策略的 `_nav.csv` 文件均为相同的 994 字节、59 行文件，列仅为 `date, nav, drawdown`，日期值为 `0..58`，净值保持 `1,000,000`，且对应日志明确记录 `有交易=False`、`交易记录数=N/A` 和 `success_zero_return`。

这批文件可以作为“原始运行产物质量问题”的可审计证据，但不能用来覆盖当前 `source_equivalence_pending`、容量失败或其他准入门槛。

## 样本与校验

| JK2BT 策略 | 原始文件 | SHA256 | 行数/列 | 原始运行结果 |
|---|---|---|---|---|
| classic momentum | `20260331_095644_81 搞市场最靓的仔！指数ETF动量轮动策略-2_nav.csv` | `a999d2d972191e621220ee3cce2a22fc15b20fbe2c379f5d04d466cca6c5f1d3` | 59 / `date,nav,drawdown` | `success_zero_return`, no trades |
| EPO | `20260331_095644_17 多品种ETF动量轮动+EPO优化_nav.csv` | 同上 | 59 / 同上 | `success_zero_return`, no trades |
| RSRS | `20260331_095644_16 动量ETF轮动RSRS择时-升级_nav.csv` | 同上 | 59 / 同上 | `success_zero_return`, no trades |
| BBI broad | `20260331_095644_85 【深度解析 七】BBI指标-大盘涨跌-宽基轮动 模型_nav.csv` | 同上 | 59 / 同上 | `success_zero_return`, no trades |
| industry rotation | `20260331_095644_21 行业ETF轮动+择时，15年至今年化收益35%，回撤16%_nav.csv` | 同上 | 59 / 同上 | `success_zero_return`, no trades |
| premium/discount | `20260331_095644_76 ETF基金溢价高收益低回测策略 改进版_nav.csv` | 同上 | 59 / 同上 | `success_zero_return`, no trades |

原始日志还显示该批运行区间统一为 `2022-01-01 ~ 2022-03-31`，而输出文件的 `date` 字段不是交易日期。这意味着即使净值曲线文件存在，也没有可与 `TargetPortfolioIntent` 逐日对齐的时间键、标的、目标权重或信号字段。

## 对准入流程的影响

- 不将这些 NAV 文件登记为 `expected_source_signals.csv` 或 source-equivalence 输入。
- 不把“运行成功零收益”解释为策略无交易的业务结论；它首先是源运行器产物缺失/退化信号。
- 现有 v4/v5/v6 数据包上的技术运行结果仍保持原状态；本清单不修改不可变 run。

## 必须补齐的源侧证据

1. 用与策略源代码同版本的 JK2BT runner 重新生成非退化运行，至少输出逐调仓日的日期、标的、信号/选择结果和权重。
2. 保存 runner 版本、源文件哈希、输入数据快照、配置和交易记录；禁止只提交 NAV 曲线。
3. 对每个策略生成独立的 `expected_source_signals.csv`，再运行现有 source-equivalence 工具并由人工复核签字。
4. 若源 runner 无法生成上述字段，应把该策略标为源侧不可比/暂停，不得通过收益或零收益绕过准入。

## 复核范围

核查目录：
`/Users/yuping/Downloads/git/jk2bt-main/logs/strategy_runs/20260331_095644/strategies`

核查日期：2026-08-01。原始产物保留在 JK2BT 工作树；本项目只登记哈希和观察结果，不复制或改写其不可变产物。
