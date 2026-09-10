#!/bin/bash
set -euo pipefail

# Unattended personal-paper controller. It never asks for a human approval;
# every decision is generated from immutable technical evidence. Any missing,
# stale or inconsistent input fails closed and emits an alert artifact.
export TZ=Asia/Shanghai
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PYTHONDONTWRITEBYTECODE=1

ENV_FILE="${ETF_ADMISSION_ENV:-/Users/yuping/.etf-strategy-admission/cron.env}"
if [ ! -f "$ENV_FILE" ]; then
  echo "missing cron environment: $ENV_FILE" >&2
  exit 2
fi
# shellcheck disable=SC1090
source "$ENV_FILE"

RELEASE_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHON="$RELEASE_ROOT/venv/bin/python"
CLI="$RELEASE_ROOT/venv/bin/etf-admission"
CONFIG="$RELEASE_ROOT/source/config/personal_forward.yaml"
SOURCE_CONFIG="$RELEASE_ROOT/source/config/data_sources.yaml"
STATE_ROOT="${ETF_ADMISSION_PERSONAL_STATE_ROOT:-/Users/yuping/.etf-strategy-admission/personal-state-v4}"
REPORT_ROOT="${ETF_ADMISSION_PERSONAL_REPORT_ROOT:-/Users/yuping/.etf-strategy-admission/personal-reports-v4}"
ALERT_DIR="$STATE_ROOT/alerts"
LOCK_DIR="$STATE_ROOT/personal-forward.lock"
TECHNICAL_ROOT="${ETF_ADMISSION_TECHNICAL_EVIDENCE_ROOT:-/Users/yuping/.etf-strategy-admission/personal-evidence}"
BUNDLE_POINTER="${ETF_ADMISSION_BUNDLE_POINTER:-/Users/yuping/.etf-strategy-admission/data/current_bundle}"
BUNDLE_ROOT="${ETF_ADMISSION_BUNDLE_ROOT:-/Users/yuping/.etf-strategy-admission/data/bundles}"
PREVIOUS_BUNDLE="${ETF_ADMISSION_PREVIOUS_BUNDLE:-}"
CANDIDATE_REPORT="${ETF_ADMISSION_CANDIDATE_REPORT:-}"
TRIAL_CENSUS="${ETF_ADMISSION_TRIAL_CENSUS:-}"
BASELINE_RUN="${ETF_ADMISSION_BASELINE_RUN:-}"
mkdir -p "$STATE_ROOT/logs" "$ALERT_DIR" "$TECHNICAL_ROOT"
if [ -z "$PREVIOUS_BUNDLE" ] && [ -f "$BUNDLE_POINTER" ]; then
  PREVIOUS_BUNDLE="$(sed -n '1p' "$BUNDLE_POINTER")"
fi

alert() {
  reason="$1"
  code="$2"
  printf '{"status":"AUTOMATED_FORWARD_BLOCKED","reason":"%s","exit_code":%s,"at":"%s"}\n' \
    "$reason" "$code" "$(date -Iseconds)" > "$ALERT_DIR/$(date +%Y-%m-%dT%H%M%S)-personal-forward.json"
}

if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  if [ -f "$LOCK_DIR/pid" ]; then
    owner="$(sed -n '1p' "$LOCK_DIR/pid")"
    if [ -n "$owner" ] && kill -0 "$owner" 2>/dev/null; then
      echo "personal forward already running as pid $owner" >&2
      exit 0
    fi
  fi
  rmdir "$LOCK_DIR" 2>/dev/null || true
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    alert "stale_or_conflicting_lock" 2
    exit 2
  fi
fi
printf '%s\n' "$$" > "$LOCK_DIR/pid"
cleanup_lock() {
  /bin/rm -f "$LOCK_DIR/pid"
  rmdir "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup_lock EXIT INT TERM

if [ ! -x "$PYTHON" ] || [ ! -x "$CLI" ] || [ ! -f "$CONFIG" ] || [ ! -f "$SOURCE_CONFIG" ]; then
  alert "release_runtime_incomplete" 2
  exit 2
fi
if ! "$PYTHON" "$RELEASE_ROOT/source/tools/release_integrity.py" verify "$RELEASE_ROOT"; then
  alert "release_integrity_failed" 2
  exit 2
fi
export ETF_ADMISSION_RELEASE_ID="$(sed -n 's/.*"release_id": "\([^"]*\)".*/\1/p' "$RELEASE_ROOT/release_manifest.json")"
export ETF_ADMISSION_RELEASE_SHA256="$(sed -n 's/.*"release_sha256": "\([^"]*\)".*/\1/p' "$RELEASE_ROOT/release_manifest.json")"

if ! "$CLI" data-source-verify --config "$SOURCE_CONFIG"; then
  alert "data_source_config_invalid" 2
  exit 2
fi

ANALYSIS_V2_WHEEL="$(find "$RELEASE_ROOT/wheels/core" -maxdepth 1 -type f -name 'analysis_v2-*.whl' -print | sed -n '1p')"
ANALYSIS_V2_WHEEL_COUNT="$(find "$RELEASE_ROOT/wheels/core" -maxdepth 1 -type f -name 'analysis_v2-*.whl' -print | wc -l | tr -d ' ')"
if [ -z "$ANALYSIS_V2_WHEEL" ] || [ "$ANALYSIS_V2_WHEEL_COUNT" -ne 1 ]; then
  alert "analysis_v2_release_artifact_missing_or_ambiguous" 2
  exit 2
fi
if ! "$CLI" dependency-verify \
  --lock "$RELEASE_ROOT/source/dependency/analysis_v2.lock.yaml" \
  --artifact "$ANALYSIS_V2_WHEEL"; then
  alert "analysis_v2_dependency_verification_failed" 2
  exit 2
fi

source_update_failed=0
fetch_code=0
if [ -n "$PREVIOUS_BUNDLE" ] && [ "${ETF_ADMISSION_FETCH_DAILY:-1}" = "1" ]; then
  mkdir -p "$BUNDLE_ROOT"
  update_attempts="${ETF_ADMISSION_UPDATE_ATTEMPTS:-3}"
  case "$update_attempts" in
    ''|*[!0-9]*) update_attempts=3 ;;
  esac
  [ "$update_attempts" -ge 1 ] || update_attempts=1
  update_delay="${ETF_ADMISSION_UPDATE_RETRY_DELAY_SECONDS:-60}"
  attempt=1
  fetch_code=1
  while [ "$attempt" -le "$update_attempts" ]; do
    set +e
    "$PYTHON" "$RELEASE_ROOT/source/scripts/update_tencent_etf_bundle.py" \
      --previous "$PREVIOUS_BUNDLE" --output-root "$BUNDLE_ROOT" \
      --target-date "$(date +%F)" --pointer "$BUNDLE_POINTER" \
      --source-config "$SOURCE_CONFIG"
    fetch_code=$?
    set -e
    [ "$fetch_code" -eq 0 ] && break
    if [ "$attempt" -lt "$update_attempts" ]; then
      sleep "$update_delay"
    fi
    attempt=$((attempt + 1))
  done
  if [ "$fetch_code" -ne 0 ]; then
    # Keep the verified previous bundle and continue through daily-paper-run.
    # That run writes an immutable DATA_BLOCKED terminal job, allowing the
    # periodic review to count the outage instead of losing the observation.
    source_update_failed=1
  fi
fi

if [ ! -f "$BUNDLE_POINTER" ]; then
  alert "immutable_bundle_pointer_missing" 2
  exit 2
fi
ACTIVE_BUNDLE="$(sed -n '1p' "$BUNDLE_POINTER")"
if [ -z "$ACTIVE_BUNDLE" ] || [ ! -d "$ACTIVE_BUNDLE" ]; then
  alert "immutable_bundle_missing" 2
  exit 2
fi
if ! "$CLI" data-bundle-verify --root "$ACTIVE_BUNDLE"; then
  alert "bundle_verification_failed" 2
  exit 2
fi
if ! "$CLI" strategy-wheel-verify \
  --wheel-dir "$RELEASE_ROOT/wheels/strategies" \
  --lock "$RELEASE_ROOT/source/dependency/strategy_wheels.lock.yaml"; then
  alert "strategy_wheel_verification_failed" 2
  exit 2
fi
if ! "$CLI" registry-verify --project-root "$RELEASE_ROOT/source" \
  --lock "$RELEASE_ROOT/source/dependency/strategy_registry.lock.yaml" \
  --parquet-root "$ACTIVE_BUNDLE" --installed; then
  alert "installed_registry_verification_failed" 2
  exit 2
fi

for required in "$CANDIDATE_REPORT" "$TRIAL_CENSUS" "$BASELINE_RUN"; do
  if [ -z "$required" ] || [ ! -f "$required" ]; then
    alert "automated_evidence_input_missing" 2
    exit 2
  fi
done

PREP_OUTPUT="$(mktemp)"
trap 'rm -f "$PREP_OUTPUT"; cleanup_lock' EXIT INT TERM
if ! "$CLI" golden-forward-prepare \
  --bundle-root "$ACTIVE_BUNDLE" \
  --source-config "$SOURCE_CONFIG" \
  --candidate-report "$CANDIDATE_REPORT" \
  --trial-census "$TRIAL_CENSUS" \
  --baseline-run "$BASELINE_RUN" \
  --release-manifest "$RELEASE_ROOT/release_manifest.json" \
  --output-root "$TECHNICAL_ROOT" \
  --project-root "$RELEASE_ROOT/source" > "$PREP_OUTPUT"; then
  alert "automated_evidence_blocked" 1
  exit 1
fi
EVIDENCE_SET="$($PYTHON -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["evidence_set"])' "$PREP_OUTPUT")"
if [ ! -f "$EVIDENCE_SET" ]; then
  alert "technical_evidence_set_missing" 2
  exit 2
fi

set +e
perl -e 'alarm 1800; exec @ARGV' "$CLI" daily-paper-run \
  --config "$CONFIG" --technical-evidence-set "$EVIDENCE_SET" \
  --target-date auto --state-dir "$STATE_ROOT" --report-dir "$REPORT_ROOT" \
  --project-root "$RELEASE_ROOT/source" --parquet-root "$ACTIVE_BUNDLE" \
  --installed-registry
code=$?
set -e
REVIEW_ROOT="$STATE_ROOT/reviews"
REVIEW_ID="personal_forward_review_$(date +%F)_${ETF_ADMISSION_RELEASE_SHA256:0:12}"
if [ ! -d "$REVIEW_ROOT/$REVIEW_ID" ]; then
  set +e
  "$CLI" forward-periodic-review \
    --book-root "$STATE_ROOT/paper" \
    --job-root "$STATE_ROOT/jobs" \
    --strategy-id etf_momentum_return --version v2 \
    --output-root "$REVIEW_ROOT" --run-id "$REVIEW_ID" \
    --technical-evidence-set "$EVIDENCE_SET"
  review_code=$?
  set -e
  if [ "$review_code" -ne 0 ]; then
    alert "automated_forward_review_failed" "$review_code"
    code="$review_code"
  fi
fi
if [ "$source_update_failed" -eq 1 ]; then
  alert "data_source_update_failed" "$fetch_code"
elif [ "$code" -ne 0 ]; then
  alert "daily_personal_forward_failed" "$code"
fi
exit "$code"
