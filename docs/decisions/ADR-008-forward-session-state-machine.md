# ADR-008：Forward Session 4.0 状态机与交易时点

## 状态

Accepted — 2026-08-01。

## 决策

正式 forward 使用 append-only `paper_session/4.0`。T 收盘生成不可变
`plan_manifest.json`，下一交易日开盘按冻结目标模拟成交，下一交易日收盘
生成 `settlement_manifest.json`。账户状态 `paper_book_state/3.0` 只是缓存，
启动时必须从 session chain replay。

账户边界由不可变 `paper_book_config/2.0` 固定，生产账户使用独立版本化根目录，
不得在检测到 `paper_session/3.0` 的根目录中静默创建 4.0 新账户。交易日和
`expected_execution_date` 来自版本化 XSHG calendar；结算必须使用实际 T+1
open 执行和 T+1 close 估值，缺失 open 时阻断，不能用收盘价代理。

计划只有 `REBALANCE`、`HOLD_LAST_TARGET`、`NO_POSITION` 三种动作。空 Intent、
`NO_SIGNAL` 和 signal data block 不能解释为清仓；P0 不引入隐式
`EXIT_TO_CASH`。漏跑日期只为会计连续性做 engineering HOLD，不补算历史信号，
也不计入官方有效样本。

## 后果

结算不会因今日信号阻断而丢失，重复运行和崩溃恢复可重放；事件链或会计损坏
会阻断新计划。旧 2.0/3.0 产物仅只读兼容。

每日 controller 固定到自校验 release，并在运行前验证 bundle、strategy wheel
和 installed registry。休市生成 `NO_NEW_SESSION`，应有交易日但 bundle stale
或 future-dated 时生成 `DATA_BLOCKED`；两者都不修改账户。HTML 只由 immutable
job/session ledger 重建，`latest.html` 不参与任何计算。
