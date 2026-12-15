# ADR-017: Dual-Basis Pricing (`raw` + `adj_factor`) and Authoritative `corporate_actions`

- **Status**: Accepted (Batch 32, `v2.0-framework-frozen`)
- **Date**: 2026-12-14

## Context

Legacy bundles (`price_basis: qfq_legacy`) store forward-adjusted (`qfq`) prices directly in `etf_market_daily.parquet`. Whenever an ETF goes ex-dividend or splits, upstream `qfq` series retroactively rescale all historical prices, causing:
1. Spurious historical revisions inside the 21-day incremental overlap window, rewriting `known_at` and risking PIT failures.
2. Double-counting if `corporate_actions` cash dividends or splits are also applied during accounting settlement.
3. Distorted premium/discount checks when `qfq` prices are compared against unadjusted published `nav`.

## Decision

1. **Storage Separation (`price_basis: raw_with_adj_factor`)**:
   - `etf_market_daily.parquet` stores unadjusted raw `open`, `high`, `low`, `close`, and real `amount` (never multiplied by `adj_factor`), plus a strictly positive finite `adj_factor` column.
   - `fetch_dual_basis_daily()` fetches `adjust="none"` and `adjust="hfq"` atomically from the **same** provider to prevent cross-provider scale mismatches, and anchors incremental `adj_factor` onto the previous bundle's scale via earliest overlap date (`anchor_adj_factor`).
   - `validate_price_continuity()` evaluates daily jumps on `close * adj_factor` when `adj_factor` is present so splits do not emit false jump warnings.
2. **Authoritative Corporate Actions (`corporate_actions.parquet`)**:
   - Authoritative dividend/split events are fetched via zero-credential HTTPS (`eastmoney_corporate_actions`, registered in `config/data_sources.yaml`) and stored in `corporate_actions.parquet` (`corporate_actions/1.0`).
   - `check_unexplained_adj_factor_jumps()` cross-checks day-over-day `adj_factor` jumps against `corporate_actions.parquet` and records **warnings** (`corporate_action_unexplained_adj_jump`) rather than fabricating events.
3. **Consumption & Accounting**:
   - `StrategyDataView.prices()` and `history()` default to `price_mode="hfq"` (multiplying OHLC by `adj_factor` before column filtering) while preserving `raw_close` and supporting explicit `price_mode="raw"`.
   - `review/etf.py` (`premium_discount_board`) prefers `raw_close` when present.
   - Execution and accounting (`daily_paper._settle_one_v4`, `portfolio/backtest.py`) always use raw prices and call `TargetWeightAccount.apply_corporate_actions()` before `pretrade_nav_open` and `execute_rebalance()`.
   - `cash.parquet` records both `session_start_cash` and `cash_before_execution = session_start_cash + dividends`.
4. **Backward Compatibility & Anti-Double-Count Guard**:
   - `verify_bundle_manifest()` hard-blocks any `qfq_legacy` bundle that also contains non-empty `corporate_actions`.
   - Incremental updates refuse cross-`price_basis` mixing. New `raw_with_adj_factor` pipelines bootstrap from a clean baseline bundle while existing `qfq_legacy` bundles remain 100% readable.
