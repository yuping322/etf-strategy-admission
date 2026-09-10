# ADR-015：区分 operational capture 与历史发布时点模型

## 状态

Accepted — 2026-08-29。

## 背景

Tencent 增量 updater 每次重取 21 日 overlap，并曾对未变化历史行统一写入本次采集时间。
这会丢失首次可得时间，使 2026-07-10 至 2026-08-27 的 35 个会话在严格 PIT 回测中被
正确阻断。本地没有覆盖全部受影响日期的逐日 immutable 快照，不能把推定发布时间伪装成
真实采集证据。

## 决策

生产 updater 使用 `operational_capture_preserve_unchanged/v2`：相同
`trade_date/security_code` 的 `open`、`close`、`amount` 均未变化时继承已有 `known_at`；
新增或任一值发生修订时使用本次采集时间。legacy bundle 缺失时间戳时统一使用本次真实采集
时间，不回填历史时间。

另允许生成隔离的 engineering bundle，使用
`tencent_daily_publication_model_2030/v1` 将交易日 20:30 Asia/Shanghai 作为模型化
`known_at`，并把来源 bundle 的原始时间保存在 `captured_at`。重建 evidence 绑定父 manifest
SHA-256、受影响会话和行数；bundle 不更新生产 pointer，且 scope 固定为
`engineering_historical_backtest_only`。

## 后果

后续 overlap 更新不再破坏未变化行的首次采集时间，真实供应商修订仍会显式获得较晚
`known_at` 并触发 PIT 约束。工程重建可用于完整历史敏感性回测，但不能作为严格采集 PIT、
forward、source equivalence、准入或生命周期升级证据；取得供应商发布日志或逐日 immutable
archive 后应另建新版本，既有 bundle 和 run 保持不可变。
