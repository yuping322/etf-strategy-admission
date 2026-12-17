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
