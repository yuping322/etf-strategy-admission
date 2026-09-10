# ADR-013：个人 Forward 决策时点以数据可得时间为准

## 状态

Accepted — 2026-08-29。

## 背景

个人自动 forward 的 ETF 日线 bundle 在交易日收盘后采集；实际
`known_at` 约为 20:30 Asia/Shanghai。旧控制器对回补/fixture 使用
`T 16:01` 作为 `decision_at`，会使 `known_at > decision_at`。PIT 校验对此
正确 fail-closed，但该旧时点也让正常的晚间自动运行无法生成次日开盘计划。

## 决策

个人自动 forward 的配置必须使用 `decision_timing_version:
post_bundle_known_at/v1`。该规则将已写入 immutable bundle 的最大数据
`known_at` 作为 `decision_at`；控制器要求该时点严格早于下一交易日 09:30 的
执行窗口，否则硬失败。计划 manifest 和配置哈希都记录该版本。

旧 `t_close_1601/v1` 只保留给历史/测试兼容，不能用于新的个人自动 release。
策略、执行模型、会计和准入状态均不在此规则中改变。

## 后果

晚间 bundle 只有在其真实可得后才可以驱动次日开盘的 paper plan，满足
`known_at <= decision_at < execution_window_start`。2026-08-17 至
2026-08-28 的失败 job、review 和 bundle 均保留只读，不能追认成有效
forward session。
