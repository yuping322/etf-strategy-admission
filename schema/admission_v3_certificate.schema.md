# Schema: Admission v3 Certificate (`admission_v3_certificate/1.0`)

生成模块：`src/etf_strategy_admission/review/gates_v3.py`（`AdmissionV3Certificate`）

用于记录候选策略在 `etf_decision_rules/3.0` 四门禁（G1–G4）下的严格 JSON-safe 判决凭证。

## 顶层字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `schema_version` | `str` | 是 | 固定为 `admission_v3_certificate/1.0` |
| `strategy_id` | `str` | 是 | 候选策略 ID |
| `rule_set_id` | `str` | 是 | 规则集版本（通常为 `etf_decision_rules/3.0`） |
| `verdict` | `str` | 是 | 枚举：`PROMOTE`、`WATCH`、`REJECT`、`BLOCKED` |
| `pass_gate` | `bool` | 是 | 当且仅当 `verdict == "PROMOTE"` 时为 `true` |
| `gate_results` | `mapping[str, object]` | 是 | 键固定为 `G1`、`G2`、`G3`、`G4`，值为各门禁结构化输出 |
| `flags` | `list[str]` | 是 | 去重后的跨门禁告警/阻断标记 |
| `summary` | `mapping[str, object]` | 是 | 包含 `gate_statuses`、`pass_count`、`watch_count`、`reject_count`、`blocked_count`、`is_core_candidate` |

## 判决不变量

1. **优先级**：`BLOCKED > REJECT > WATCH > PROMOTE`。
2. **Fail-Closed**：未知门禁状态一律按非 `PASS` 降级为 `WATCH`。
3. **核心代理约束**：若 `is_core_candidate == true` 且 `flags` 包含 `PROXY_UNVERIFIED`，最高判决封顶为 `WATCH`。
4. **严格 JSON**：所有 `NaN`、`±inf` 须转为 `null`；`numpy` 标量/数组、`pandas.Series` 与 `set` 须序列化为确定性 JSON 类型（`set` 排序输出）。
