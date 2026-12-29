# forward_coverage/1.0

输入为登记的账本、首个计划日、截止时间、XSHG 日历、原始计划、结算和尝试。输出 coverage.parquet，每行按 book、cohort、execution_date 唯一。plan_date 是计划日期，execution_date 是下一开市日。due 表示已越过结算截止点。reason 保持 ADR-022 首因，issues 补充所有已知异常。technical_pass 仅代表原始时点与状态通过。valid_forward_session 还要求完整链、独立资格、输入和时间证明。缺失或异常一律不得计入。缺失收益为空。只读核验须在副本重放。过往快照首日选首份可见计划，更早的缺日不推断。

复评按同批次日历统计，配对必须两边均有效且快照相同。无订单不展示成交率。无效日中断连续计数。禁止从外部收益表单独产生升级决定。

独立批次以到期的执行日为分母。窗口为最近 20 和 60 个到期日，全期另列。迟到和缺日不计有效样本。工程观察只展示账务结果。paired 还要求同一发布及非空共同快照。target_diff、filled_diff、positions_diff 分别比较目标权重、实际买卖方向与股数、收盘股数，缺任一侧时留空。连续有效且目标不同合为一段。paired_difference 只保留共同有效记录。double_slippage_net 按完整账逐日净收益再扣一次原滑点绝对值后复合。
