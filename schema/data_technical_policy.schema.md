# `data_technical_policy/1.0`

This is an automatically generated technical conformance record for one
immutable data bundle. It does not represent a legal licence opinion or a
human sign-off. `technical_status=PASS` means the bundle manifest, table
hashes, schema and declared PIT metadata passed local checks. `license_status`
is informational (`not_assessed` is valid for personal research).

Required fields include `policy_id`, `bundle_id`, `bundle_manifest_sha256`,
`provider`, `source_version`, `exporter_release`, `exporter_sha256`,
`dataset_schemas`, `adjustment_policy`, `known_at_policy`, `pit_policy`,
`technical_status`, `hard_blocks`, and `generation_mode=automatic`.

When a bundle contains `dataset_readiness`, the policy copies it verbatim as
`dataset_readiness` and exposes its version as `dataset_readiness_policy`.
Optional datasets may be `LATE` while `technical_status=PASS`; a core-forward
dataset can never be late in a passing verified bundle. Strategy-level required
dataset freshness checks remain independent and fail closed.

Personal forward also binds the credential-free source adapter configuration via
`source_config_sha256`, `source_config_schema` and `configured_source_ids`. A
provider mismatch, invalid source configuration or missing source configuration
is an automatic block; credentials are never persisted in this artifact.
