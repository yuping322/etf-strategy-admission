# ETF Review Outputs Schema 1.0

## 1. 必需评审表

| 逻辑表 | 用途 |
|---|---|
| single_strategy_board | 收益、风险、成本、活跃和集中度 |
| period_board | research/validation/lockbox/forward |
| yearly_board | 年度稳定性 |
| execution_cost_board | 执行价和成本敏感性 |
| tradability_board | 拒单、部分成交和目标偏差 |
| capacity_board | ADV、规模和参与率 |
| etf_exposure_board | ETF、clone、index、sleeve、国家、币种暴露 |
| gate_review_board | Gate on/off 和误判 |
| regime_review_board | 市场状态分层 |
| overlap_risk_board | 收益、回撤、同亏和底层暴露重叠 |
| combo_marginal_board | leave-one-out/add-one 边际贡献 |
| longitudinal_board | forward 衰减与现实执行偏差 |
| evaluation_contract_board | 策略家族、评价 profile、主指标和必需 Review board |
| decision_table | 最终评审建议和原因 |
| intent_risk_board | 每个完整目标快照的风险限额与实际值 |
| product_quality_board | 产品身份、跟踪误差、NAV/IOPV、stale evidence |
| gate_counterfactual_board | Gate 与 always-on 反事实差异 |
| relative_value_episode_board | D1/D3/D5 closure 和 episode adverse excursion |
| evaluation_rule_board | 版本化门槛长表，Decision 唯一经济输入 |

## 2. 共同字段

```text
run_id, schema_version
strategy_id, strategy_version
family, evaluation_family, evaluation_profile, evaluation_profile_version
scenario_id, period_label
n_observations
source_quality
evidence_status
warning_codes
rule_version
```

`evidence_status`：

```text
ok
not_applicable
data_missing
insufficient_sample
blocked
proxy
```

数值缺失必须有 evidence status。

`product_quality_board` 至少包含 `product_type`、`cross_border`、
`underlying_market_id`、`currency`、`tracking_index_status`、
`tracking_error`、`nav_iopv_coverage`、`reference_age`、
`mean_premium_discount`、`stale_ratio`、`max_stale_days`、
`selected_exposure` 和 `evidence_status`。Relative Value 另需
`unresolved_anomaly_count`，异常值不得以 `ok` 进入 Decision。

## 3. 单策略最低指标

```text
annual_return, annual_volatility, sharpe, sortino, calmar
max_drawdown, drawdown_duration, recovery_days
win_rate, best_month, worst_month
turnover, cost_drag, fill_ratio, avg_cash_weight
best_year_contribution, ex_best_year_return
top_5_day_contribution, top_10_day_contribution
top_etf_contribution, top_index_contribution
clone_concentration, sleeve_concentration
```

## 4. Overlap 最低指标

```text
pnl_corr
drawdown_corr
same_crash_day_ratio
stress_corr
etf_weight_overlap
tracking_index_overlap
clone_group_overlap
sleeve_overlap
active_day_overlap
same_experiment_family
family_variant_corr
```

## 5. Combo Marginal

报告候选加入前后：

```text
return, sharpe, max_drawdown, worst_day
same_crash_loss, turnover, cost, capital_usage
index/sleeve concentration
capacity
```

以及全部 delta。禁止只给优化后的最终权重。

## 6. Decision Table

```text
engineering_status
admission_decision
recommended_role
confidence
hard_block_codes
positive_evidence_codes
defect_tags
lockbox_result
forward_result
cost_decay
tradable_decay
capacity_status
clone_concentration
combo_delta_sharpe
combo_delta_max_drawdown
same_crash_overlap
overfitting_evidence_status
trial_count_total
dependency_version
rule_version
review_note
```

Decision：

```text
Promote
Watch
DataBlocked
Reject
NotEvaluated
```

Decision Engine 只能读取已经生成的 Review Outputs，不能重算收益或读取原始行情。
