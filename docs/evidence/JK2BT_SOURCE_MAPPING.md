# JK2BT ETF 来源映射

本页只说明“哪个上游文件支持哪个研究族”和当前参数差异，不把来源文件的回测结论当作本项目的 admission 证据。源文件的路径、SHA256 和 claims 以 [`dependency/jk2bt_strategy_sources.yaml`](../../dependency/jk2bt_strategy_sources.yaml) 为准。

## 映射表

| Bundle | JK2BT 参考文件 | 已提取的来源规则 | 当前 bundle 规则 | 状态 |
|---|---|---|---|---|
| `etf_premium_discount` | `76 ETF基金溢价高收益低回测策略 改进版.txt` | 日频开盘；昨日已知净值；溢价低于 -2.5%；无信号时阈值向 -1.5% 放宽；成交额下限 1000 万；最多 2 只 | T 收盘 close / T-1 NAV；绝对溢价过滤；Top 2；流动性过滤；自适应阈值；T+1 开盘执行 | **待等价性复核** |
| `etf_momentum_classic` | `81 搞市场最靓的仔！指数ETF动量轮动策略-2.txt` | 日频；约 21 日相对历史价格动量；第一名；强于历史参考价才持有 | `jk2bt_v1` 已使用 21 日参考价、3 日均值、Top 1、进出阈值；fixture profile 保留通用基线 | **待等价性复核** |
| `etf_momentum_r2` | `17 多品种ETF动量轮动+EPO优化.txt` | 34 日 log-price 回归；年化收益 × R²；月初调仓 | `jk2bt_v1` 已使用 34 日、250 年化、annualized return × R²、Top 3、月调仓 | **待等价性复核** |
| `etf_momentum_rsrs` | `16 动量ETF轮动RSRS择时-升级.txt` | 10 日乖离动量；RSRS N=18、Z-score 窗口 M=1100、阈值 0.7；60 分钟 MA20 止损 | `jk2bt_v1` 已声明 index daily、10 日 momentum、RSRS 18/1100/0.7 和 intraday stop 参数；缺数据时阻断 | **待等价性复核** |
| `etf_bbi_broad` | `85 【深度解析 七】BBI指标-大盘涨跌-宽基轮动 模型.txt` | 30 分钟；BBI 21/34/55/89；宽基市场相对强弱 gate；上市滞后 20 日 | `jk2bt_v1` 已使用 30m BBI 21/34/55/89、index gate、listing lag 20、Top 1 | **待等价性复核** |
| `etf_industry_rotation` | `21 行业ETF轮动+择时，15年至今年化收益35%，回撤16%.txt` | 周三 11:15；行业 ETF 对应指数；BBI 21/34/55/89；市场 gate；511880 防守资产；上市滞后 20 日 | `jk2bt_v1` 已使用 30m BBI 行业组排名、周三调度、11:15 元数据、market gate 和 511880 fallback | **待等价性复核** |
| `etf_epo_lowcorr` | `17 多品种ETF动量轮动+EPO优化.txt` | Top 3；34 日动量；1200 日收益协方差；EPO anchored，lambda=10、w=0.2 | `jk2bt_v1` 已使用 34 日候选、1200 日协方差、Top 3、EPO anchored allocation、单 ETF cap | **待等价性复核** |

## 如何使用

1. 在具有 `jk2bt-main` 的机器上执行 `evidence-verify`，确认源文件没有漂移。
2. 由研究人员逐项补齐参数映射、无未来函数、成交时点、成本、上市历史和防守资产规则。
3. 将等价性报告、完整 trial census、research/validation/lockbox 结果作为新的不可变 artifact；不要直接把 `equivalence_status` 改成 `verified`。
4. 在等价性和 lockbox 证据完成前，Decision 最多为 `Watch` 或 `DataBlocked`，不能 Promote。

`jk2bt_v1` profile 已将表中的 source 参数传入对应 Python branch；源文件 hash 通过只证明“引用的上游文件仍是同一个文件”，仍不证明当前 Python bundle 与 JK2BT 行为相同。需要真实数据逐项对照，特别是 intraday gate、reference index、listing lag、成本和防守资产切换。
