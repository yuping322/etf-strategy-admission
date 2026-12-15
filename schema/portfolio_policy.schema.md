# Schema: `portfolio_policy/1.0` & Portfolio Ledger Artifacts

- **Config File**: `config/portfolio_policy.yaml`
- **Ledger Root**: `<state_root>/portfolio/strategy_id=<portfolio_id>/` (reuses `paper_session/4.0`)

## `portfolio_policy/1.0` Fields

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `schema_version` | string | yes | Must equal `"portfolio_policy/1.0"`. |
| `portfolio_id` | string | yes | Unique portfolio book identifier. |
| `allocation_mode` | string | no | Default `"static_weight"`. |
| `strategy_weights` | list[mapping] | yes | Non-empty list of `{strategy_id, version, weight}` with `weight in [0, 1]` and `sum(weight) <= 1.0`. Every entry must be enabled in `DailyPaperConfig.strategies`. |
| `risk_limits` | mapping | no | Optional caps in `[0, 1]`: `max_gross_exposure`, `max_single_instrument_weight`, `max_sector_weight`, `max_clone_group_weight`, `min_cash_buffer`. |
| `breach_policy` | string | no | `"cap_and_park_cash"` (default) or `"reject"`. |

## Session Artifacts (`trade_date=YYYY-MM-DD/`)

- Standard `paper_session/4.0` files (`plan_manifest.json`, `target_portfolio_intent.parquet`, `carried_target_portfolio_intent.parquet`, `planned_orders.parquet`, `settlement_manifest.json`, `execution.parquet`, `holdings.parquet`, `cash.parquet`, `daily_portfolio_pnl.parquet`).
- `portfolio_target.json`: `portfolio_id`, `trade_date`, `status`, `policy_sha256`, `raw_weights`, `target_weights`, `cash_weight`, `attribution_by_code`, `post_cap_attribution_by_code`, `breaches`, `blocks`.
- `risk_breaches.json` (`portfolio_risk_breaches/1.0`): structured breach records (`rule_id`, `scope`, `observed_weight`, `limit_weight`, `action`).
- `../portfolio_book_config.json` (`portfolio_book_config/3.0`): immutable portfolio book metadata (`portfolio_id`, `portfolio_policy_sha256`, `allocation_mode`, `breach_policy`).
