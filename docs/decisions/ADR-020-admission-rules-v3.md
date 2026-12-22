# ADR-020: ETF 策略准入 v3.0 四门禁（G1–G4）与阻断优先级

- 状态：Accepted
- 日期：2026-12-22
- 关联配置：`config/etf_decision_rules/3.0/rules.yaml`、`config/instrument_macro_buckets.yaml`
- 关联模块：`data/splice.py`、`review/lookthrough.py`、`review/residual.py`、`review/counterfactual.py`、`review/gates_v3.py`

## 背景

既有 `etf_decision_rules/2.0` 准入框架主要依赖上市后 ETF 历史与单维指标，存在四类盲区：

1. **晚上市盲区**：29/50 只 ETF 晚于 2015-01-01 上市，回测缺失 2015 股灾、2018 熊市等极端压力窗口。
2. **穿透重叠**：多个“策略”实则共享国债/黄金/纳指等宏观顺风桶，表面分散、压力期共振。
3. **残差正交性不足**：缺乏对冻结核心篮子的多变量残差夏普、R² 与尾部相关性检验。
4. **反事实脆弱性**：历史低利率顺风放大债基与货基收益，且部分组合可能高度依赖单一顺风资产。

## 决策

1. 新增 `etf_decision_rules/3.0`（保留 `2.0` 完全不变），在 `rules.py` 中提供 `is_v2_or_newer_rules()`，使 `config.py` 与 `runner.py` 对 `2.0`/`3.0` 统一执行严格情景与硬风控门禁。
2. 引入四个可独立运行、只读诊断的附加准入门禁（G1–G4）：
   - **G1 (`data/splice.py`)**：因果向后比率拼接（支持 `price` 与 `DR007` 的 `annualized_rate_pct` 序列类型）、上市偏差退化检查与历史压力窗口 MDD 门禁。拼接行必须填充有效的 `adj_factor`、OHLC、`known_at` 与合成流动性 `amount` 以兼容价格契约和执行模拟器。
   - **G2 (`review/lookthrough.py`)**：全历史宏观桶与克隆组穿透重叠度（时间平均与压力期）、拥挤顺风桶权重监控；支持 `calendar_dates` 重索引以保留全现金日。
   - **G3 (`review/residual.py`)**：对核心篮子的多变量 OLS 残差夏普（Newey-West `t`）、R²、左尾相关性与边际贡献。强制自由度与最小样本数（`max(60, k + 2)`）保护。
   - **G4 (`review/counterfactual.py`)**：低利率漂移折价、利率陡升冲击（仅作用于非负长债权重，窗口不足时按实际天数分摊）及 LOAO 单桶替换现金归因。
3. **统一判决优先级（Fail-Closed）**：
   - `BLOCKED > REJECT > WATCH > PROMOTE`
   - 非有限数据（`NaN`/`±inf` 收益率或净值）、契约硬错误触发 `BLOCKED`。
   - 空数据、窗口样本缺失、未对齐日期、缺失持仓或缺失持仓资产收益一律降级为 `WATCH`，禁止静默放行 `PASS`。
   - 若核心候选存在 `PROXY_UNVERIFIED` 且其他门禁全过，最高判决封顶为 `WATCH`。
4. **诊断工具隔离**：`tools/run_v3_gate_diagnostic.py` 在评估 `core_engine_ids` 内策略时强制执行留一法自排除（leave-one-out），避免自我比较污染 G2/G3。

## 后果

- 既有 `etf_decision_rules/2.0` 纸盘与回归运行零行为变化。
- 新候选接入 `3.0` 规则前必须同时提供 `instrument_macro_buckets.yaml` 映射、并满足 `schema/admission_v3_certificate.schema.md` 契约。
- `tools/release_integrity.py` 已登记 `instrument_macro_buckets.yaml` 的 schema 摘要校验。
