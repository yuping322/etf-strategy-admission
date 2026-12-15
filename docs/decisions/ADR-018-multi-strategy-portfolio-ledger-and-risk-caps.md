# ADR-018: Multi-Strategy Portfolio Ledger, Net Execution, and Hard Risk Controls

- **Status**: Accepted (Batch 32, `v2.0-framework-frozen`)
- **Date**: 2026-12-14

## Context

Previously, `PortfolioAllocator` existed as an isolated module while `daily_paper.py`, `daily_report.py`, `cli.py`, and `run_personal_forward_cron.sh` executed single strategies independently without cross-strategy netting, portfolio-level risk caps, or a dedicated portfolio ledger.

## Decision

1. **Three-Stage Dual-Track Pipeline**:
   - **Stage 1**: Each enabled strategy runs in isolation and writes its own `paper_session/4.0` shadow ledger under `state_root/paper/strategy_id=<strategy_id>/`.
   - **Stage 2**: When `DailyPaperConfig.portfolio_policy` is configured, `_run_portfolio_layer()` validates that every `(strategy_id, version)` in `portfolio_policy.yaml` is enabled in `DailyPaperConfig.strategies`, extracts each strategy's effective target (`target_portfolio_intent.parquet` or `carried_target_portfolio_intent.parquet`, scaled by `exposure_multiplier`), and runs `PortfolioAllocator.aggregate()`.
   - **Stage 3**: The aggregated net target is persisted and settled in an independent `paper_session/4.0` book under `state_root/portfolio/strategy_id=<portfolio_id>/` alongside `portfolio_book_config.json` (`portfolio_book_config/3.0`), `portfolio_target.json`, and `risk_breaches.json`.
2. **Mixed-State & Fail-Closed Semantics**:
   - `REBALANCE` (`READY`) -> uses new `intent`.
   - `HOLD_LAST_TARGET` -> uses `carried_target` (never zeroed).
   - `NO_POSITION` -> empty target (allocation parks in cash).
   - Any policy strategy in `FAILED` / `BLOCKED_DATA` / `BLOCKED_ACCOUNTING` / `TIMED_OUT` (or missing artifacts) -> **Fail-Closed**: the portfolio does not recompute targets; it writes `HOLD_LAST_TARGET` (if prior target exists) or `NO_POSITION` with `plan_status="BLOCKED_SUBSTRATEGY"` and `blocks=["SUBSTRATEGY_FAILED:..."]`.
   - `breach_policy: reject` with breaches -> writes `HOLD_LAST_TARGET` / `NO_POSITION` with `plan_status="REJECTED_RISK_LIMIT"`.
3. **Post-Cap Attribution**:
   - `PortfolioAggregationResult.post_cap_attribution_by_code` proportionally rescales each strategy's contribution by `target_weights[code] / raw_weights[code]` so attribution sums match actual capped portfolio weights.
4. **Backtest, Reporting & Periodic Review**:
   - `etf-admission portfolio-backtest` runs multi-strategy net-execution backtests and reports fee savings vs weighted independent execution.
   - `daily_report.py` renders both an overview block on `date=YYYY-MM-DD/index.html` and a standalone detail page `date=YYYY-MM-DD/portfolio_id=<portfolio_id>.html`.
   - `forward-periodic-review --book-type portfolio --book-root <state_root>/portfolio` supports reviewing the portfolio ledger without single-strategy ID conflicts.
