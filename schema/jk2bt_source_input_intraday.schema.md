# JK2BT Frozen Intraday Source Input Schema 1.1

`source_input_manifest.json` describes the immutable raw-minute Parquet consumed by
the external JK2BT source-signal extractor. It is a data-machine artifact, not an
admission or approval artifact.

Required fields:

```text
schema_version, source_provider, source_version, source_tables,
source_table_sha256, start, end, security_codes, row_count,
rows_by_security, data_sha256, frequency, timezone, adjustment,
pit_rule, authorization_ref, captured_at, source_metadata_status, columns
```

The Parquet table must contain exactly these canonical fields at minimum:

```text
trade_date, security_code, open, high, low, close, volume, amount
```

Invariants:

- `schema_version` is `jk2bt_source_input_intraday/1.1`.
- `trade_date` retains real intraday timestamps; missing bars must not be forward-filled.
- `security_code` uses `XSHG`/`XSHE` suffixes and is unique with `trade_date`.
- `source_table_sha256` and `data_sha256` are content hashes of the source files and emitted Parquet.
- `frequency` is `raw_intraday`; the extractor, not the builder, performs 30m/60m resampling.
- `timezone`, `adjustment`, `pit_rule`, authorization reference and capture time are provenance fields.
- `source_metadata_status` is `provided` only when all provenance fields are explicit and authorization is not `pending`; otherwise it remains `pending` and cannot satisfy governance.
- The builder refuses to overwrite a non-empty output directory and never manufactures missing rows.
