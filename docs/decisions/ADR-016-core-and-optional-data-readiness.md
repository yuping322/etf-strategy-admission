# ADR-016：核心行情与可选 Review 数据分级

## 状态

Accepted — 2026-09-04。

## 背景

2026-08-27 与 2026-09-01 的 personal cron 在 Tencent ETF 日行情已经覆盖目标交易日后，
仍因 Eastmoney 单位净值没有同时覆盖全部 7 只 ETF 而整体失败。次交易日 bundle 随后补齐
相应 NAV，表明故障是上游发布时间差异或短暂查询不完整，不是核心行情缺失。

`nav_iopv` 在平台契约中是可选数据，黄金 `etf_momentum_return/v2` 只声明
`etf_market_daily` 和 `etf_instrument_master`。旧 updater 却把 NAV 全量到齐作为发布 bundle
的硬条件，绕过了策略自己的 Data Requirements，造成可选 Review 数据阻断 intent、execution
和 accounting。跟踪指数、benchmark、index market 与 regime 也由 updater 同步抓取，具有同类
单点故障风险。

## 决策

采用 `core_forward_optional_review_lag/v1`：

- Tencent `etf_market_daily` 是网络数据中的 core-forward 层。目标交易日必须覆盖
  `instrument_master` 中全部有效 ETF；任一证券缺失、抓取失败、未来日期或 PIT/manifest
  不一致均 hard block，旧 pointer 不变。
- Eastmoney `nav_iopv`、tracking benchmark、benchmark、index market 和 regime 是
  optional-review 层。逐实体抓取失败或目标日尚未发布时，保留前一 immutable bundle 的行，
  新 bundle 标记 `LATE`，并记录目标日、采集时点、最新日期、缺失实体和异常摘要。
- Readiness 证据写入 bundle manifest 并由 manifest hash 绑定；verifier 根据实际表重新计算，
  拒绝虚假的 READY、遗漏 active universe 或目标日之后的数据。
- Optional `LATE` 只允许不声明依赖该数据集的策略继续。任何把 NAV 或其他可选数据声明为
  required 的策略，仍由现有 Data Requirements 的 stale/missing gate 阻断。
- 次日 overlap 抓取可在新的 immutable bundle 中补齐延迟数据；不得修改历史 bundle、job、
  Review 或把失败会话追认为有效 forward 样本。

## 被否决的方案

单纯增加重试次数不能覆盖收盘后数小时甚至次日才发布的数据，只会推迟失败。把 NAV 伪造为
行情、沿用旧 NAV 却标记 READY、跳过核心行情完整性校验，都会破坏 PIT 或掩盖硬错误。为每个
上游单独拆一套账户和账本会扩大依赖方向，也没有必要。

## 后果

黄金动量例行不再被无关 NAV 延迟误伤；核心行情错误仍保持 fail closed。Review 能明确看到
哪些数据、哪些证券、滞后到哪一天，并可在数据补齐后使用新 bundle 重算。该变更只调整数据
发布 Gate 和证据，不改变策略公式、参数、调仓、执行价、收益计算、会计或准入状态。
