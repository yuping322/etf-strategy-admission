# Schema: `instrument_catalog/1.0`

- **File**: `config/instrument_catalog.yaml`
- **Purpose**: Authoritative static metadata for ETF universe expansion without editing Python fetch/update scripts.

## Top-Level Fields

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `schema_version` | string | yes | Must equal `"instrument_catalog/1.0"`. |
| `instruments` | mapping | yes | Non-empty mapping keyed by normalized `SECURITY_CODE` (e.g., `510300.SH`). Duplicate normalized keys fail closed. |

## Per-Instrument Fields

| Field | Type | Required | Constraints / Defaults |
| --- | --- | --- | --- |
| `asset_type` | string | no | Default `"etf"`. |
| `product_type` | string | no | Allowed: `domestic_equity`, `bond`, `money`, `commodity`, `cross_border`, `reit`. Must agree with `cross_border`. |
| `cross_border` | bool | no | Default `false`. Must equal `product_type == "cross_border"`. |
| `cash_equivalent` | bool | no | Default `product_type == "money"`. |
| `currency` | string | no | Default `"CNY"`. |
| `sleeve` | string | yes | Non-empty asset sleeve label. |
| `sector` | string | no | Used by `PortfolioAllocator.max_sector_weight`; defaults to `sleeve`. |
| `clone_group_id` | string | yes | Non-empty clone group identifier (e.g., `CSI300`, `GOLD`). |
| `settlement_cycle` | string | no | Must be `"T+0"` or `"T+1"` (default `"T+1"`). |
| `listing_date` | string \| null | no | Optional authoritative `YYYY-MM-DD` listing date. |
| `delisting_date` | string \| null | no | Optional `YYYY-MM-DD` delisting date. |
| `underlying_market_id` | string | no | Defaults to `clone_group_id`. |
| `tracking_index` | mapping \| null | no | When non-null, requires `code` and `index_id` (sets `tracking_index_status="required"`); optional `role`, `include_in_index_market_daily`, `index_market_code`. When `null`, sets `tracking_index_status="not_applicable"`. |
