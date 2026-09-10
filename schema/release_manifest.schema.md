# Runtime Release Manifest `etf_runtime_release/2.0`

`etf_runtime_release/1.0` remains read-only legacy compatibility. Personal
forward uses `2.0`.

The release manifest is the immutable runtime input for official forward. It
must be selected explicitly; `latest` and a mutable workspace path are not
formal release references.

Required fields:

- `schema_version`: exactly `etf_runtime_release/2.0`;
- `release_id`: unique release identifier;
- `release_sha256`: SHA256 of the release directory/manifest calculation used
  by the release builder;
- `source`: how the release was materialized (for example, locked strategy
  wheels copied into an isolated release directory);
- `core_wheel_dir`: immutable directory containing the core wheel;
- `strategy_wheel_dir`: immutable directory containing the strategy wheels;
- `venv`: isolated runtime environment used by the release.

Invariants:

1. every wheel in `wheel_dir` must pass `strategy_wheels.lock.yaml`;
2. the configured `release_sha256` must equal this manifest's hash;
3. a release manifest is immutable; a changed wheel, dependency, strategy
   source, or execution policy requires a new `release_id` and hash;
4. the official runner fails closed when the manifest is missing, selected
   implicitly, or inconsistent with configuration.
