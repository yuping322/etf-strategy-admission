# Schema: `corporate_actions/1.0`

- **File**: `<bundle_root>/corporate_actions.parquet` (optional table registered in `config/data_catalog.yaml`)
- **Producer**: `eastmoney_corporate_actions` (registered in `config/data_sources.yaml`)

## Columns

| Column | Type | Required | Description |
| --- | --- | --- | --- |
| `ex_date` | datetime64[ns] | yes | Normalized ex-dividend / split effective date. |
| `security_code` | string | yes | Normalized instrument code (e.g., `510300.SH`). |
| `action_type` | string | yes | Allowed: `cash_dividend`, `split`, `reverse_split`. |
| `cash_per_share` | float64 | yes | Cash dividend per share (`>= 0`, `0.0` for splits). |
| `split_ratio` | float64 | yes | Share multiplier (`> 0`, `1.0` for cash dividends). |
| `source` | string | no | Data source identifier (e.g., `eastmoney_corporate_actions`). |
| `known_at` | timestamp (Asia/Shanghai) | no | Capture/publication timestamp. |

## Compatibility & Cross-Check Rules

- **Anti-Double-Count Guard**: Bundles with `price_basis: qfq_legacy` (or omitted) MUST NOT contain non-empty `corporate_actions.parquet`; `verify_bundle_manifest()` blocks with `qfq_legacy_conflicts_with_corporate_actions`.
- **Unexplained Jump Warning**: For `raw_with_adj_factor` bundles, `check_unexplained_adj_factor_jumps()` flags any day-over-day `adj_factor` ratio deviating from `1.0` by `> 1e-4` without a matching `(security_code, ex_date)` record as a warning (`corporate_action_unexplained_adj_jump`).
