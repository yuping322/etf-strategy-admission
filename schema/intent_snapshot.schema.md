# Intent Snapshot 1.0

每个 `READY` 的完整目标组合必须产生一条不可变 Snapshot；`NO_REBALANCE`
不得携带目标行，`READY` 的空目标表示显式清仓。

```text
strategy_id, strategy_version, intent_id, as_of_date
is_full_snapshot, cash_target_weight, total_risk_target
universe_snapshot_id, profile_id, runtime_spec_hash, intent_hash
```

`intent_hash` 对按 `security_code,target_weight` 稳定排序后的 Intent 行计算。

