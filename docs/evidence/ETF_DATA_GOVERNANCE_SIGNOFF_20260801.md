# ETF 外部数据治理签字单

> LEGACY SNAPSHOT（2026-08-01）：本文仅保留旧 official 人工数据签字流程的历史
>记录。个人自动 forward 不要求填写、提交或等待本签字单；数据技术一致性由
>`data_technical_policy/1.0` 自动检查。

对应不可变 bundle：
`var/evidence/golden_momentum/data_bundle_tencent_20260731_v2`
（golden `etf_momentum_return/v2` official-forward candidate）

RSRS 的补充 bundle：`etf_real_tencent_20260731_full_v5_index`，增加
`index_market_daily` 的 CSI300 高/低/收盘序列；该补充表需要同一治理责任人单独确认。

BBI/行业轮动的技术验证 bundle：`etf_real_jk2bt_qp_20240628_intraday`，增加
从 JK2BT QuantsPlaybook 1 分钟数据重采样的 30m 表；该来源、重采样口径、覆盖范围
和授权也必须单独确认，不能沿用 Tencent/Eastmoney 的签字。

## 已核验的技术事实

- bundle source provider：`tencent_fqkline+eastmoney_nav`
- source version：`20260731/qfq-day+regime-csi300-sma200-v1+nav-eastmoney-v2+tracking-index-v1+index-csi300-ohlc-v1`
- manifest：7/7 tables PASS（含 `index_market_daily`）
- 行情范围：2018-01-02 至 2026-07-31
- NAV：7 只 ETF，各 2,087 条；`iopv` 当前明确为空
- exporter release：`fetch_tencent_etf_bundle@20260801`
- exporter SHA256：`8ed4937fbfb71693092dccc4ff29a44cec57ce553e5cd5fa8df97db5695603c8`
- adjustment policy：`qfq-day`
- known-at policy：`T_close_manifest_known_at`
- PIT policy：`known_at<=decision_at;effective_interval_master`
- 不可变 bundle 根目录：`var/evidence/golden_momentum/data_bundle_tencent_20260731_v2`

## 责任人必须确认并签字

1. Tencent 复权日线和 Eastmoney 单位净值的使用许可、保存期限和用途符合内部政策。
2. 采集时区、交易日、复权口径、NAV 定义和异常处理已复核。
3. `known_at`/PIT 规则与研究使用时点一致；不存在未来数据或幸存者偏差。
4. 允许该 bundle 被用于 `etf_momentum_return/v2` 的 admission review 和 official forward。

授权引用 / ticket：________________________________________

数据负责人（姓名、岗位）：_______________________________

质量负责人（姓名、岗位）：_______________________________

生效时间（ISO-8601）：________________  失效时间：________________

PIT/用途确认：□ 已确认  签字日期：________________

备注：____________________________________________________

签字前，该 bundle 只能作为工程验证输入，不能作为正式准入数据源。
完成后必须把真实字段传给 `data-governance-policy-approve`，生成
`data_governance_policy/2.0`；不能用本页占位符或代码自动代签。
# LEGACY SNAPSHOT（2026-08-01）

本文仅保留旧 official 人工数据签字流程的历史记录。个人自动 forward 不要求填写、
提交或等待本签字单；数据技术一致性由 `data_technical_policy/1.0` 自动检查。
