# ADR-005：Review reference data 的来源与适用范围

状态：Accepted（2026-07-31）

## 决策

数据机在外部 bundle 中增加两类 Review-only 数据：

1. `nav_iopv` 的 `nav` 来自 Eastmoney 公布的 ETF 单位净值历史接口
   (`eastmoney_fund_etf_fund_info_em_v1`)；`iopv` 保留为显式空值，不把 NAV 冒充盘中 IOPV。
2. `tracking_benchmark_returns` 来自各 ETF 基金概况声明的跟踪指数，再由 Tencent 日线
   接口获取指数价格收益。当前映射固定为 CSI300、CSI500、创业板、CSI1000、沪深300医药
   卫生和中证全指证券公司；518880 黄金 ETF 的 `tracking_index_code` 显式为空，Review
   标为 `not_applicable`，不把黄金现货代理成股票指数。

规则与来源版本写入 bundle source version；这些表只供 Review，不进入策略 signal、
TargetPortfolioIntent、成交模拟或会计。若来源、指数映射或发布日期语义变化，必须新建
bundle 和版本，不覆盖旧 run。

## 边界

NAV 只证明有公开单位净值观察，不证明 IOPV 或实时折溢价；tracking error 只证明当前
映射下的指数相对误差，不替代 source equivalence、lockbox approval 或 trial census。
