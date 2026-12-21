# Paper 例行发布对照表

例行 GHA 的 **workflow 定义**在默认分支 `main`；**执行代码**固定 checkout `CODE_VERSION_TAG`。
修 bug 时：从 Actions 名里的 pin tag 检出对应版本（例如 `git checkout v2.1.2-paper-combos`）。

## 当前 pin：`v2.1.2-paper-combos`

| Actions 显示名 | Workflow 文件 | COMBO_NAME | State 分支 | Config | portfolio_id |
| --- | --- | --- | --- | --- | --- |
| `paper@v2.1.2-paper-combos / combo-a-core-def` | `paper-combo-a-core-def.yml` | `combo_a_core_def` | `paper-state/combo-a-core-def` | `daily_paper_combo_a.yaml` | `combo_a_core_def_v1` |
| `paper@v2.1.2-paper-combos / combo-b-balanced-6` | `paper-combo-b-balanced-6.yml` | `combo_b_balanced_6` | `paper-state/combo-b-balanced-6` | `daily_paper_combo_b.yaml` | `combo_b_balanced_6_v1` |
| `paper@v2.1.2-paper-combos / combo-c-alpha-div` | `paper-combo-c-alpha-div.yml` | `combo_c_alpha_div` | `paper-state/combo-c-alpha-div` | `daily_paper_combo_c.yaml` | `combo_c_alpha_div_v1` |

## 命名约定

- **策略组 ID**（`COMBO_NAME` / state 分支）：稳定，不随 patch tag 改名；与 `portfolio_id` 词干一致。
- **Actions 显示名 / `CODE_VERSION_TAG`**：带 pin tag；发新 pin 时同步改 workflow `name:`、`env.CODE_VERSION_TAG`、`workflow_dispatch` 默认值。
- **State 分支**：跨同一策略组的 patch 升级连续复用，不因 tag  bump 新建空账本。

## 发新 pin（例：`v2.1.3-paper-combos`）

1. 在 `main` 合入修复后打 tag。
2. 更新三个 workflow 的显示名与 `CODE_VERSION_TAG` / `code_ref` 默认值。
3. 更新本文对照表；不必改 state 分支名。

## 历史 state 分支（已迁移）

| 旧分支 | 新分支 |
| --- | --- |
| `paper-state/combo-a` | `paper-state/combo-a-core-def` |
| `paper-state/combo-b` | `paper-state/combo-b-balanced-6` |
| `paper-state/combo-c` | `paper-state/combo-c-alpha-div` |

## 扩展与主力纸盘：`main`（COMBO D–L）

`COMBO A/B/C` 保持锁定在 `v2.1.2-paper-combos` 不动；`COMBO D–L` 跟踪 `main` 并采用错峰 5 分钟的独立状态分支运行：

| 档位 / 定位 | Workflow 文件 | Cron (UTC) | State 分支 | Config | portfolio_id |
| --- | --- | --- | --- | --- | --- |
| COMBO D（扩展 6 策略） | `paper-combo-d-nextgen-6.yml` | `58 9 * * 1-5` | `paper-state/combo-d-nextgen-6` | `daily_paper_combo_d.yaml` | `combo_d_nextgen_6_v1` |
| COMBO E（宏观 QDII 5 策略） | `paper-combo-e-macro-qdii-5.yml` | `3 10 * * 1-5` | `paper-state/combo-e-macro-qdii-5` | `daily_paper_combo_e.yaml` | `combo_e_macro_qdii_5_v1` |
| COMBO F（全天候 5 策略） | `paper-combo-f-all-weather-5.yml` | `8 10 * * 1-5` | `paper-state/combo-f-all-weather-5` | `daily_paper_combo_f.yaml` | `combo_f_all_weather_5_v1` |
| **Tier 1 极稳型 COMBO G** | `paper-combo-g-zero-eq-all-weather-4.yml` | `13 10 * * 1-5` | `paper-state/combo-g-zero-eq-all-weather-4` | `daily_paper_combo_g.yaml` | `combo_g_zero_eq_all_weather_4_v1` |
| **Tier 2 进取平衡型 COMBO H** | `paper-combo-h-growth-all-weather-3.yml` | `18 10 * * 1-5` | `paper-state/combo-h-growth-all-weather-3` | `daily_paper_combo_h.yaml` | `combo_h_growth_all_weather_3_v1` |
| **Tier 3 全球进攻型 COMBO I** | `paper-combo-i-global-offensive-2.yml` | `23 10 * * 1-5` | `paper-state/combo-i-global-offensive-2` | `daily_paper_combo_i.yaml` | `combo_i_global_offensive_2_v1` |
| COMBO J（G70+低波趋势 30%） | `paper-combo-j-g70-lowvol-exfi30.yml` | `28 10 * * 1-5` | `paper-state/combo-j-g70-lowvol-exfi30` | `daily_paper_combo_j.yaml` | `combo_j_g70_lowvol_exfi30_v1` |
| COMBO K（G55+双均线/外汇门控） | `paper-combo-k-g55-exfi20-gates25.yml` | `33 10 * * 1-5` | `paper-state/combo-k-g55-exfi20-gates25` | `daily_paper_combo_k.yaml` | `combo_k_g55_exfi20_gates25_v1` |
| COMBO L（全天候 Alpha 波动率目标） | `paper-combo-l-all-weather-alpha.yml` | `38 10 * * 1-5` | `paper-state/combo-l-all-weather-alpha` | `daily_paper_combo_l.yaml` | `combo_l_all_weather_alpha_v1` |
