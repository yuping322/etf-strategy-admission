# Schema 索引

Schema 是字段和不变量的权威来源。

| Schema | 语义 |
|---|---|
| [Strategy Card](strategy_card.schema.md) | 策略身份、假设、版本、数据、执行、风险和证据 |
| [Strategy Data Requirements](strategy_data_requirements.schema.md) | 策略 bundle 的逻辑数据、字段、因子和 PIT 要求 |
| [Strategy Profile](strategy_profile.schema.md) | 一个策略版本的可发布参数、调仓频率和额外数据依赖 |
| [Target Portfolio Intent](target_portfolio_intent.schema.md) | 策略在一个决策时点提交的完整目标组合 |
| [Execution Record](execution_record.schema.md) | 目标差分形成的订单、成交、费用和拒绝 |
| [Daily Portfolio PnL](daily_pnl.schema.md) | 实际账户按交易日的资金收益和状态 |
| [Review Outputs](review_outputs.schema.md) | 统一评审表和最终决策 |
| [Strategy Taxonomy](strategy_taxonomy.schema.md) | 策略家族、评价 profile 和必需 Review board |
| [Lockbox Approval](lockbox.schema.md) | immutable run 的参数/数据/决定审批引用 |
| [Trial Census](trial_census.schema.md) | 显式研究 trial matrix 的不可变统计摘要 |
| [JK2BT Frozen Intraday Source Input](jk2bt_source_input_intraday.schema.md) | JK2BT raw-minute 输入、覆盖和数据治理 provenance |
| [ETF Data Governance Signoff](data_governance_signoff.schema.md) | bundle 许可、PIT、用途和质量责任人签核引用 |
| [Forward Session 4.0 / State 3.0](forward_session.schema.md) | append-only plan/settlement、replay cache 和状态不变量 |
| [Governance Evidence](governance_evidence.schema.md) | data policy、equivalence approval、strategy freeze、forward eligibility |
| [Runtime Release Manifest](release_manifest.schema.md) | immutable release id、release hash、core/strategy wheel 与 venv provenance |
| [Technical Data Policy](data_technical_policy.schema.md) | immutable bundle 的自动技术 conformance，不是商业授权签字 |
| [AI Audit](ai_audit.schema.md) | 自动审计引擎、输入 hash、检查、hard block 和建议 |
| [Equivalence Audit](equivalence_audit.schema.md) | candidate report 与自动审计绑定的等价性结论 |
| [Strategy Freeze v2](strategy_freeze_v2.schema.md) | 依赖、数据、trial、baseline 和 release 的自动冻结 |
| [Forward Eligibility v2](forward_eligibility_v2.schema.md) | personal paper 的自动资格门禁 |
| [Technical Evidence Set](technical_evidence_set.schema.md) | personal forward 唯一的 hash-bound 输入清单 |
| [Instrument Macro Buckets](instrument_macro_buckets.schema.md) | 50 只 ETF 宏观桶、代理指数序列类型、久期与拖累映射 |
| [Admission v3 Certificate](admission_v3_certificate.schema.md) | G1–G4 四门禁判决凭证、优先级与严格 JSON 契约 |
| `etf_strategy_equivalence/1.0` | 外部 source signal 与 admission intent 的 hash、键一致性和权重误差证据 |

所有 Schema 必须带版本。破坏兼容性的字段、主键或语义变化增加 major version；新增可选字段增加 minor version。
