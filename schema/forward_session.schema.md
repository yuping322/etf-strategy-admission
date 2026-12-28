# Forward Session 4.0 / State 3.0

## Scope

`paper_session/4.0` is the official ETF forward event contract. Existing
`paper_session/2.0` and `3.0` artifacts remain replay-only and are never
rewritten. A session directory is keyed by strategy and plan date and contains
one immutable `plan_manifest.json`; settlement is appended as one immutable
`settlement_manifest.json`.

The account root also contains immutable `paper_book_config/2.0`. Its
`book_id`, initial cash, strategy roster, calendar identity, release identity,
and state schema define the account boundary. A root containing legacy v3
sessions cannot be opened as a v4 account.

## Plan manifest

Required fields are `session_id`, `strategy_id`, `strategy_version`,
`plan_date`, `expected_execution_date`, `action`, `plan_status`, `intent_id`,
`carried_intent_id`, `target_snapshot_sha256`, `data_bundle_sha256`,
`data_policy_id`, `evidence_set_id`, `freeze_id`, `release_sha256`, `known_at`,
`decision_at`, `decision_timing_version`, `execution_window_start`,
`previous_settlement_sha256`, and
`created_at`. `action` is one of `REBALANCE`, `HOLD_LAST_TARGET`, or
`NO_POSITION`. An empty intent never means exit-to-cash. `REBALANCE` requires a
non-empty target; `HOLD_LAST_TARGET` requires a carried target.

`decision_timing_version` identifies the immutable rule used to derive
`decision_at`. New personal runs use `post_bundle_known_at/v1`: `decision_at`
equals the captured `known_at` and must be strictly before
`execution_window_start`. Historical v4 plans created before this field was
introduced remain replayable read-only artifacts.

`planned_orders.parquet` is an estimate of target notionals known at T close
and must carry `order_semantics=SIMULATED_TARGET_NOTIONAL`; it is not a broker
share order.

`expected_execution_date` is the next session from the versioned XSHG
calendar, not the next weekday and not a date inferred from available price
rows. The execution ledger must value the frozen target and existing holdings
at the actual T+1 open; T close is never a substitute for an unavailable open.

## Settlement manifest

Required fields are `session_id`, `plan_manifest_sha256`, `settlement_date`,
`execution_sha256`, `holdings_sha256`, `cash_sha256`, `daily_pnl_sha256`,
`settlement_status`, `operational_timeliness`, `accounting_status`, and
`created_at`. Settlement references the frozen plan target and never reruns a
strategy.

## Replay invariants

Plans form a strict chain through `previous_settlement_sha256`; a later plan
cannot follow an unsettled plan. Hash mismatch, missing referenced artifacts,
or a failed accounting invariant is `BLOCKED_ACCOUNTING`. The state file is a
cache containing `last_plan_date`, `last_settled_date`, `last_rebalance_date`,
`last_target_snapshot`, `cash`, `holdings`, `nav`,
`last_settlement_sha256`, and `replay_sha256`; it is rebuilt from the event
chain whenever absent or inconsistent.

## Daily runtime invariants

An `auto` run on an exchange holiday writes `NO_NEW_SESSION`; an expected
session whose market/NAV bundle is stale or future-dated writes
`DATA_BLOCKED`. Neither case mutates strategy sessions or account balances.
The fixed release, bundle, strategy wheel registry, universe membership and
calendar hashes are persisted in the daily job. Report HTML is a projection of
those immutable artifacts and `latest.html` is presentation-only.

## Batch 32 Portfolio Ledger Extension (`portfolio_book_config/3.0`)

- Portfolio books reuse `paper_session/4.0` under `<state_root>/portfolio/strategy_id=<portfolio_id>/trade_date=YYYY-MM-DD/` alongside `portfolio_target.json`, `risk_breaches.json`, and `../portfolio_book_config.json` (`schema_version: portfolio_book_config/3.0`).
- `cash.parquet` includes `session_start_cash` (pre-dividend) and `cash_before_execution` (`session_start_cash + dividends`).

## Forward evidence (ADR-022)

Only a settled and unblocked automated or official session may count. Read
timezone-aware capture times in Asia/Shanghai. The plan must satisfy
`known_at <= decision_at <= created_at < execution_window_start`, with the
decision at or after the plan day's close and the window at the next XSHG
session's 09:30 open. Require a PASS, ON_TIME, T1_SETTLED receipt created
from execution-day close until strictly before the following XSHG open.
A missing or ambiguous timestamp, missing validity flag, replay or pending
plan contributes no forward evidence. Raw accounting and incident rows remain.
