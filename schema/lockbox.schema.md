# ETF Lockbox Approval Schema 1.0

`lockbox.json` 是参数、策略池、数据快照和准入决定的不可变审批引用。它只能引用一个
已经完成的 immutable run；生成前必须满足 `admission_decision=Promote`、
`equivalence_status=verified` 且没有 hard block。当前系统不会从收益或 `Watch` 自动生成
lockbox。

必需字段：

```text
schema_version, lockbox_id, strategy_id, strategy_version
decision_run_id, decision_sha256, run_manifest_sha256, data_snapshot_sha256
strategy_artifact_hashes, lockbox_end, approver, reason, created_at, rule_version
```

`strategy_artifact_hashes` 至少包含 runtime_spec/profile/daily_pnl/decision_table 的 SHA256。
`approver` 和 `reason` 必须由有权限的责任人提供；本项目只负责校验引用和不可变落盘，
不替代外部审批制度。
