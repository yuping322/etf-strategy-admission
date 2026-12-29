# portfolio_forward/1.0

研究批次由实验、首日、发布、规则、成员版本与配置、政策和初始本金共同确定。每日输入为不可变数据快照、实际运行发布及各成员 technical_evidence_set 与独立基线。按 strategy_id、version、profile_id 唯一定位，逐项核对真实试验材料、时效、状态、数据、发布与摘要。禁止跨目录、缺件、错配、过期或 latest。输出为成员缺口清单与工程回执，缺少组合授权一律不授予自动前瞻资格。

隔离演练按批次和日期发布。每日输入内容一致时重试只读核验，冲突时拒绝。失败尝试另存，成功回执关联前日回执，保留可断网校验的快照、策略配置、运行身份、账本与检查结果。正式资格和演练严格分离。

## ADR-023 限定输入

每个目录按 strategy_id / strategy_version / profile_id 定位。禁止符号链接。所有外部证据文件在入库前须核实来源，摘要校验只能证明封存后的完整性。

- baseline.json 包含上述三项身份、profile_sha256、rule_sha256、execution=paper_next_open_v2、status=COMPLETE、decision=PASS 或 PROMOTE、run_id、reference_run_id。run_manifest、decision_file、snapshot_manifest 均指向包内相对 JSON 路径，各自提供同名加 _sha256 字段。清单和判决需绑定身份与运行编号。清单含状态、配置摘要、规则摘要、执行口径和快照摘要，判决与基线一致。
- trial_census.json 包含三项身份、trial_count_total、status=complete 及 source_evidence_id。trial_matrix.csv 有 trial_id、run_id、profile_id、config_sha256、run_manifest_sha256、source_evidence_id、run_status、start、end。总数一致、trial_id 唯一、试验完成且不越研究截点。基线在矩阵中唯一匹配，config_sha256 对应锁定的 profile_sha256。缺失、失败和取消试验须在研究侧保留，不能通过删除失败记录获取资格。
- expected.parquet 与 actual.parquet 是独立参考和当前实现的信号导出。基线提供 expected_sha256、actual_sha256。reference_run_id 等于 source_evidence_id 且不同于 run_id。trade_date 和 security_code 联合唯一，target_weight 在 0 到 1 之间。信号不得越过截点，标的 Jaccard 至少 0.99，权重比对必须通过。

## 登记与核验

np_registration/1.0 固定 first、until、cutoff、inputs、release、registered_at。登记早于首日收盘，cutoff < first < until。采集时段为计划日收盘至下一开市前，按上海时间判断。每日按成员生成 technical_evidence_set 和冻结、审计、资格等材料。portfolio_eligibility/1.0 绑定成员摘要、cohort、day、book、policy、release、evidence_class 和 allowed，evidence_set_id 为内容摘要。仅专用加载器可消费。最终计数要求计划和结算均在登记区间且通过复核。
