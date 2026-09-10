# JK2BT ETF 研究库存与迁移边界

本页是“候选库存”，不是准入清单。`jk2bt-main/strategies` 同时包含股票、基金、指数、研究笔记和多个魔改版本；文件名命中 ETF/基金/指数并不能证明它是可直接迁移的 ETF 策略。因此正式运行只登记 `dependency/jk2bt_strategy_sources.yaml` 中有 hash 的来源。

## 当前已登记的七个 JK2BT 研究族

| 研究族 | Bundle | 主要变动点 | 仍需完成 |
|---|---|---|---|
| 经典截面动量 | `etf_momentum_classic` | 21 日参考、3 日平滑、Top 1、日调仓 | 逐交易日 source signal 对照 |
| 动量 × R² | `etf_momentum_r2` | 34 日 log-price 回归、年化收益 × R²、月调仓 | 回归实现、月初语义、成本对照 |
| 动量 + RSRS | `etf_momentum_rsrs` | 10 日动量、RSRS N18/M1100、指数 gate、盘中止损 | 指数与分钟数据逐日对照 |
| 宽基 BBI | `etf_bbi_broad` | BBI 21/34/55/89、30 分钟、宽基 gate | 盘中信号时点和上市滞后对照 |
| 行业 ETF 轮动 | `etf_industry_rotation` | 行业组排名、周三 11:15、BBI、511880 防守 | 行业映射和防守切换对照 |
| 低相关 / EPO | `etf_epo_lowcorr` | 1200 日协方差、Top 3、anchored EPO | 协方差样本、约束和权重对照 |
| NAV/IOPV 溢价折价 | `etf_premium_discount` | T-1 NAV、-2.5% 阈值、自适应到 -1.5%、Top 2 | 开盘成交、净值发布时点、公司行为对照 |

## analysis_v2 对照基线

`etf_momentum_return` 是单独的 `analysis_v2_v2` bundle，不冒充 JK2BT 来源。它覆盖
analysis_v2 ETF 域明确存在的 plain trailing-return + low-volatility rank 语义，使用
20 日收益/波动窗口、加权百分位排名和逆波动目标权重。这样可以把“经典动量”和
“plain return baseline”作为两个可独立证伪的研究族，避免同一 Card 混入不同信号定义。

## 后续扩展分层

1. **同族参数变体**：只新增 Profile 和 source evidence；不能复制 execution/accounting/review。
2. **新信号族**：新增一个 bundle 单文件入口，并声明新的 Data Requirements；Core 不变。
3. **新增数据集**：先登记 `config/data_catalog.yaml` 和 Provider loader，再允许策略声明；未登记数据集直接阻断。
4. **真实等价性**：在外部数据机器导出 source signals，使用 `equivalence-verify` 生成不可变报告；`PASS` 仍需人工复核，不自动把 Card 标成 verified。

## 迁移判定

候选文件只有在以下四项均具备时才进入正式 bundle：

- 可定位的策略输入、决策时点和成交时点；
- 无未来函数的可重建公式；
- 可映射到 ETF 目标权重语义；
- source hash、数据 snapshot 和逐日 signal equivalence 证据。

没有这些证据的脚本保留在研究库存，不复制进生产运行路径，也不把源文件中的收益/回撤数字当作 admission 证据。
