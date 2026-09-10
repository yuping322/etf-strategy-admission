# ETF Data Governance Signoff Schema 1.0

`data_governance_signoff.json` binds explicit data and quality attestations to
one verified immutable bundle. The builder never infers authorization or PIT
correctness from prices and cannot be used with a pending authorization reference.

Required fields:

```text
schema_version, signoff_id, bundle_id, bundle_manifest_sha256,
source_provider, source_version, data_approver, quality_approver,
authorization_reference, pit_statement, purpose, effective_at,
created_at, rule_version, status
```

The signoff is valid only when the referenced bundle passes
`data-bundle-verify`; the manifest hash is immutable and included in the
signoff identity. `status=SIGNED` records the explicit attestations supplied
to the command; it does not assert identity verification outside the project.
