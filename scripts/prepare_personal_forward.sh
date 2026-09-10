#!/usr/bin/env bash
set -euo pipefail

# One-command personal technical preparation. No human approval or secret is
# accepted here; source credentials belong to the data machine's secret store.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EVIDENCE_ROOT="$ROOT/var/evidence/golden_momentum/automated_personal_forward_v1"

uv run etf-admission golden-forward-prepare \
  --bundle-root "$ROOT/var/evidence/golden_momentum/data_bundle_tencent_20260731_v2" \
  --source-config "$ROOT/config/data_sources.yaml" \
  --candidate-report "$ROOT/var/evidence/analysis_v2_momentum_tencent_v7_source_exact_20260731/equivalence_report.json" \
  --trial-census "$ROOT/var/evidence/golden_momentum/trial_census/golden_momentum_trial_census_20260801_v1/trial_census.json" \
  --baseline-run "$ROOT/var/runs/analysis_v2_momentum_return_tencent_20260731/run_status.json" \
  --release-manifest "$ROOT/var/evidence/golden_momentum/release_manifest.json" \
  --output-root "$EVIDENCE_ROOT"
