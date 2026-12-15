# `core_forward_optional_review_lag/v1`

`dataset_readiness` is hash-bound metadata inside `etf_data_bundle_manifest/1.0`.
It records whether each network-fed dataset reached the bundle's target session;
it does not change table bytes or make a stale dataset valid for a strategy that
declares that dataset as required.

## Inputs and output

Inputs are the immutable table files, the target XSHG session, the operational
capture timestamp, the expected entity universe and sanitized per-entity fetch
errors. The output has this shape:

```yaml
policy_version: core_forward_optional_review_lag/v1
target_session: YYYY-MM-DD
captured_at: ISO-8601-with-timezone
datasets:
  etf_market_daily:
    role: core_forward
    required_for: [intent, execution, accounting]
    entity_key: security_code
    expected_entities: [510300.SH]
    latest_date_by_entity: {510300.SH: YYYY-MM-DD}
    missing_entities: []
    fetch_errors: {}
    status: READY
```

`entity_key` may be null only for a singleton series such as `regime_daily`.
`latest_date_by_entity` values are an ISO date or null. `fetch_errors` contains
short diagnostic strings only and must not contain credentials.

## Invariants

- `etf_market_daily` is `role=core_forward`; every ETF active in
  `instrument_master` on `target_session` must appear in `expected_entities`.
- `nav_iopv` covers the same active ETF universe but is
  `role=optional_review`. Tracking, benchmark, index and regime tables are also
  optional Review evidence.
- `status=READY` if and only if every expected entity has latest date equal to
  `target_session` and `fetch_errors` is empty. Otherwise status is `LATE`.
- Core market `LATE`, an invalid/future date, false latest-date evidence, an
  unsupported policy version or a manifest/table mismatch blocks verification.
- Optional `LATE` does not block bundle verification. Consumers that declare
  the optional dataset as required still fail closed on missing or stale data.
- Publication writes a new immutable directory and atomically advances the
  explicit pointer only after manifest verification. Existing bundles and runs
  are never overwritten or retroactively upgraded.

## Failure modes

Core source errors, incomplete active-universe market rows and invalid PIT data
abort publication and leave the prior pointer unchanged. Optional source errors
or publication lag retain predecessor rows, emit exact readiness evidence and
allow only consumers whose declared requirements remain satisfied. A later
overlap fetch may backfill the delayed rows into a new bundle without modifying
the earlier bundle.

## Batch 32 Additions (`source_by_entity`, `price_basis`, `corporate_action_warnings`)

- `datasets.etf_market_daily.source_by_entity`: per-symbol audit mapping `{source_id, failover_used, retries, warnings}` recorded without polluting `fetch_errors`.
- `bundle_manifest.yaml` `price_basis`: optional enum `qfq_legacy` | `raw_with_adj_factor` (default `qfq_legacy`).
- `corporate_action_warnings`: optional list of `corporate_action_unexplained_adj_jump` warnings when `adj_factor` steps without a matching `corporate_actions` record.
