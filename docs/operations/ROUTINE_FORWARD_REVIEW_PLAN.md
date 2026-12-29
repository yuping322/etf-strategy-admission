# 例行前瞻纸盘运行与 20 / 60 / 120 日赛马淘汰计划

> 2026-12-29 补充。下文保留原 A–P 研究计划，不能直接作为合格天数或自动升级依据。A–R 现状、N/P 工程演练、资格限制与复评口径见[运行手册](FORWARD_EVIDENCE_RUNBOOK.md)。

更新时间：2026-12-22（覆盖 **34 个正式策略** / **`COMBO A–P` 16 套独立 `-r1` 钉住发布组合**，其中 `COMBO M / O` 为去 `fear_greed` 核心稳健双决赛、`COMBO N / P` 为去 `fear_greed` 核心进取双决赛）。

## 1. 核心原则：从“加策略”切换到“攒证据 + 做减法”

当前工程底座与 16 套例行纸盘（`COMBO A–P`）已全部就绪。在完成 60 个有效交易日前瞻观察前：
- **冻结参数与池子**：不对已上线 `r1` 组合做就地参数微调或临时换标的（例如 E1 中的 `usd_trend_10y_park_v2` 及 `COMBO J/K` 就地配置改动已暂缓，后续如需升级必须走独立 `v2` / `-r2` 版本）。
- **赛马而非全买**：`COMBO A–L` 与新增去 `fear_greed` 双主线四决赛（核心稳健 **`COMBO M` vs `COMBO O`** / 核心进取 **`COMBO N` vs `COMBO P`**）同台前瞻赛马；60 日复评后只保留 **2–3 套**进入小资金实盘，其余停用或归档。
- **全部组合独立钉住版本**：`COMBO A–P` 均已按独立 `paper-combo-*-r1` tag 与 commit SHA 钉住（详见 [PAPER_RELEASES.md](PAPER_RELEASES.md)），并由次日巡检工作流 `paper-health.yml` 校验回执。

---

## 2. 分阶段执行计划

### Phase 0：合入与首日健康验收（Day 0–1，**已于 2026-12-21 完成**）

1. 12 个 `paper-combo-*-r1` 工作流按 5 分钟严格错峰（17:43–18:38 CST）完成首日验收，`paper-health.yml` 巡检已上线。
2. 持续巡检项：
   - **必检 1（全量绿灯）**：12 个 workflow 全部 `success`，各自 `paper-state/combo-*` 分支均产生当日 `state/jobs/job_id=*/manifest.json`（`status=PASS`）与 `state/portfolio/strategy_id=*/trade_date=*/settlement_manifest.json`（`operational_timeliness=ON_TIME`）。
   - **必检 2（`COMBO I` QDII 溢价链）**：确认 `paper-combo-i-global-offensive-2.yml` 日志中 `--sync-nav` 成功同步 `etf_nav_iopv.parquet`（限定 `global_offensive_4etf_pool`），`global_off_4etf_ma200_v2` 的 8% 裸价溢价门禁生效。
   - **必检 3（`COMBO K` 外汇宏观链）**：确认 `paper-combo-k-g55-exfi20-gates25.yml` 日志中 `--fx-only --fx-source fred` 成功生成 `macro_fx_usdcny.parquet`，`etf_usd_trend_gated` 不再触发 `BLOCKED_DATA`。

### Phase 1：20 日预警期（Day 1–20，约 1 个自然月）

**目标**：只验工程可靠性与摩擦假设，不按短期盈亏淘汰策略。

- **运行工具**：将各组合 state 目录或拉取的 `paper-state/*` 放于同一目录后执行：
  ```bash
  PYTHONPATH=src python3 tools/summarize_combo_horse_race.py --state-root <states_dir>
  ```
- **20 日硬预警门禁（任一触发即排查，不直接改策略逻辑）**：
  - 作业有效率（`Job PASS`）`< 95%` 或出现连续 2 日 `DATA_BLOCKED`；
  - 实测单边交易成本（含佣金+滑点）持续高于回测假设 **15 bps**（基准 8 bps）；
  - 出现任意会计守恒、hash 冲突或风控未拦截异常；
  - 组合级单日回撤超过对应档位历史最差单日（`COMBO G > -3.0%`，`COMBO H > -3.5%`，`COMBO I > -5.5%`）。

### Phase 2：60 日赛马与组合精简（Day 21–60，约 1 个季度）

**目标**：从 `COMBO D–L`（9 套新组合）中优胜劣汰出 **2–3 套**核心候选，停掉冗余工作流。

| 赛道 | 参赛主力 | 60 日保留标准（需同时满足） | 淘汰 / 归档条件 |
| :--- | :--- | :--- | :--- |
| **第一档·极稳压舱** | `COMBO G` vs `COMBO F` vs `COMBO J` | `Job PASS >= 95%`，前瞻 MDD `> -5.0%`，Sharpe `>= 0.80`（或优于同期纯债/货基），与同期回测偏差可控 | 同赛道内相关性 `> 0.90` 且夏普/回撤明显落后者归档 |
| **第二档·进取平衡** | `COMBO H` vs `COMBO L` vs `COMBO K` | `Job PASS >= 95%`，前瞻 MDD `> -8.0%`，Sharpe `>= 0.80`，无宏观源频繁断流 | `COMBO K` 若 `macro_fx_usdcny` 稳定性不足或未显著跑赢无宏观依赖的 `COMBO H/J`，优先淘汰 |
| **第三档·全球进攻** | `COMBO I` vs `COMBO D` vs `COMBO E` | `Job PASS >= 95%`，前瞻 MDD `> -15.0%`，高溢价期 `COMBO I` 8% 熔断记录正常 | 与主赛道相关性 `> 0.85` 且无额外收益弹性的组合归档 |

**预期精简结果**：60 日后只保留 **3 套**（例如：`COMBO G` 或 `COMBO H` 作为低波主力 + `COMBO I` 作为全球进攻，两者 12 年日收益相关性仅 `0.64`，外加 1 套最佳观察备选），其余 workflow 禁用以降低运维负担。

### Phase 3：120 日小资金实盘准入与底座监控（Day 61–120，约半年）

1. **小资金实盘门槛**：连续 120 个有效交易日零会计/风控事故、`Job PASS >= 95%`、实际滑点与回测偏差可控后，按“第一档 40%–50% / 第二档 30%–40% / 第三档 15%–25%”起步试运行。
2. **共用底座专项监控（`etf_zero_eq_defensive_parity`）**：
   - 该策略同时是 `COMBO G / H / J / K / L` 的防御底座，需单独跟踪其 MA120 债熊切换至 `511880.SH` 的触发频率与磨损，避免利率宽幅震荡市下反复拉锯。
3. **自动降级 / 止损红线**：
   - 任何实盘候选组合前瞻回撤突破 12 年历史 MDD 的 **1.3 倍**（`COMBO G > -5.1%`，`COMBO H > -5.7%`，`COMBO I > -17.8%`），自动降级为 `WATCH` 并减仓至半仓或回退货基复查。
