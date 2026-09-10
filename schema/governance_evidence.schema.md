# Governance evidence contracts

All four artifacts are immutable, explicitly selected inputs. A `latest`
alias is not a formal input.

## `data_governance_policy/2.0`

Approves a future production policy: provider/source version, exporter release
and hash, dataset schemas, timezone, adjustment and PIT/`known_at` rules,
allowed purpose, authorization reference, effective/expiry dates, data owner,
and quality owner. Every bundle produces a conformance receipt. Provider,
source, exporter, schema, or PIT drift blocks the run and invalidates the
policy.

## `equivalence_approval/1.0`

Binds strategy/version and source evidence to the immutable candidate report
hash and records expected/actual frame hashes plus timing, source
independence, universe, ranking, and weighting checks. `verified` requires a
candidate `PASS` and every check true; changing a Card field is not an
approval.

## `strategy_freeze/1.0`

Binds the Card/Profile/Requirements/strategy wheel, `analysis_v2` artifact,
equivalence approval, explicit trial census, data policy, baseline run,
execution policy, and `observed_through=2026-07-31`. Any dependency hash or
strategy rule change requires a new strategy version/freeze.

## `forward_eligibility/1.0`

Validator-generated only. It is allowed only when equivalence is verified,
trial census is complete, policy is signed and valid, freeze hashes match,
lifecycle is approved for paper, and no PIT/execution/accounting hard block
exists. Official eligibility is restricted to `etf_momentum_return/v2` in the
golden forward configuration.
