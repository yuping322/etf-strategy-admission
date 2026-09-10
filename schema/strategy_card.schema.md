# ETF Strategy Card Schema 1.0

## 1. 作用

Strategy Card 是正式策略定义的唯一登记源。主键：

```text
strategy_id + version
```

进入 `import_validation` 后内容 hash 锁定。

## 2. 必需字段组

| 字段组 | 必需内容 |
|---|---|
| identity | schema_version、strategy_id、version、display_name、status、family |
| hypothesis | economic_logic、expected_edge、falsification |
| universe | sleeves、selection rule、listing/liquidity/clone policy |
| signal_definition | features、score、gate、selection、allocation、rebalance |
| execution | decision_time、effective_from、entry model、alternatives、reject behavior |
| data | logical sources、known-at、PIT risks、units |
| evidence | source project、revision、trial census、research/validation/lockbox |
| defects | 至少一个缺点或明确 no-known-defect 声明及监控规则 |
| risk_budget | portfolio/single/sleeve/underlying/turnover limits |
| admission | requested role、minimum decision、hard blocks |
| ownership | owner、created_at、strategy entrypoint |

## 3. 示例

```yaml
schema_version: etf_strategy_card/1.0
strategy_id: etf_momentum_rsrs
version: v1
display_name: ETF 动量与 RSRS 轮动
status: registered
family: rotation

hypothesis:
  economic_logic: 中期趋势在多资产 ETF 间存在持续性，RSRS 用于削减系统性弱势阶段暴露。
  expected_edge: 周频调仓、成本后在 validation 和 lockbox 获得正的风险调整收益。
  falsification: lockbox 净超额不为正，或成本/替换/参数邻域后收益消失。

universe:
  sleeves: [broad_style, sector_theme, defensive, diversifier]
  universe_policy: liquid_etf_v1
  min_listing_days: 120
  min_adv_20d_cny: 50000000
  clone_policy: best_liquidity_tracking_cost
  allow_cross_border: true

signal_definition:
  features:
    - {name: r2_momentum, version: v1, window: 25}
    - {name: volatility, version: v1, window: 20}
  score: weighted_rank_v1
  gate: {gate_id: rsrs_csi300, gate_version: v1}
  selection: {type: sleeve_top_k, top_k: 3, max_per_sleeve: 1}
  allocation: {type: inverse_volatility, max_weight: 0.40}
  rebalance: {type: weekly, drift_threshold: 0.05}

execution:
  decision_time: T_after_close
  effective_from: T_plus_1_open
  primary_model: next_open
  alternatives: [next_close]
  max_participation: 0.02
  min_trade_notional_cny: 10000
  allow_renormalize_after_reject: false

data:
  sources:
    - {logical_name: etf_market_daily, known_at: T_close_confirmed}
    - {logical_name: etf_instrument_master, known_at: effective_interval}
  point_in_time_risks: [listing_history, delisted_funds, cross_border_calendar]

evidence:
  external_project: analysis_v2
  external_code_revision: pending
  equivalence_report_path: pending
  experiment_family: etf_momentum_rsrs
  final_experiment_id: pending
  trial_census_status: missing
  research_period: [2015-01-01, 2020-12-31]
  validation_period: [2021-01-01, 2023-12-31]
  lockbox_period: [2024-01-01, 2026-12-31]

expected_defects:
  - momentum_crash
  - whipsaw_turnover
  - cross_border_premium_risk

risk_budget:
  max_portfolio_weight: 0.50
  max_single_etf_weight: 0.40
  max_sleeve_weight: 0.60
  max_underlying_index_weight: 0.40
  max_monthly_turnover: 2.00

admission:
  requested_role: Core
  minimum_decision: Watch
  hard_blocks: [pit_failed, no_lockbox, accounting_unbalanced, unknown_asset_policy]

ownership:
  owner: etf_research
  created_at: 2026-07-31T12:00:00+08:00
  strategy_entrypoint: pending
```

## 4. Enum

- family: `momentum/rotation/allocation/timing_overlay/premium_discount/intraday/arbitrage`；
- status: `draft/registered/import_validation/admission_validated/rejected/paper/shadow/small_live/scale/degrade/retired`；
- role: `Core/Window/Overlay/Defensive/None`；
- sleeves: `broad_style/sector_theme/defensive/diversifier`；
- decision time: `T_intraday/T_close/T_after_close/T_plus_1_preopen`；
- source quality: `external_unverified/proxy/import_validated/admission_validated/paper/live`。
- `evidence.equivalence_status: verified` 必须同时声明 `equivalence_report_path`；运行前校验报告的 strategy/version/source evidence、PASS 状态和人工复核标记。
- family 会由 admission core 映射为版本化 `evaluation_profile`；带 `signal_definition.gate.gate_id` 的策略进入 `timing_overlay` profile。映射和必需 Review board 见 [Strategy Taxonomy](strategy_taxonomy.schema.md)。

## 5. 版本规则

Universe、Feature、Score、Gate、Selection、Allocation、Rebalance、Execution 或 Risk Overlay 实质变化必须新版本。修复影响历史 Intent 的 bug 也必须增加 patch version 并重跑。

## 6. 缺点词表初版

```text
momentum_crash, whipsaw_turnover, trend_lag, regime_sensitive,
sector_concentrated, clone_concentrated, underlying_overlap,
liquidity_small, aum_shrink, tracking_error, premium_discount_risk,
cross_border_calendar, stale_overseas_price, fx_exposure,
bond_duration_risk, commodity_basis_risk, cost_sensitive,
parameter_sensitive, sample_short, no_lockbox, no_trial_census
```
