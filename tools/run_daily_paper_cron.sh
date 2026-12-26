#!/bin/bash
set -euo pipefail

export TZ=Asia/Shanghai
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PYTHONDONTWRITEBYTECODE=1
ADMISSION_HOME="${ETF_ADMISSION_HOME:-$HOME/.etf-strategy-admission}"
ENV_FILE="${ETF_ADMISSION_ENV:-${ADMISSION_HOME}/cron.env}"
if [ ! -f "$ENV_FILE" ]; then
  echo "missing cron environment: $ENV_FILE" >&2
  exit 2
fi
# shellcheck disable=SC1090
source "$ENV_FILE"

RELEASE_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHON="$RELEASE_ROOT/venv/bin/python"
CLI="$RELEASE_ROOT/venv/bin/etf-admission"
CONFIG="$RELEASE_ROOT/source/config/daily_paper.yaml"
export ETF_XSHG_CALENDAR_OVERRIDES="${ETF_XSHG_CALENDAR_OVERRIDES:-$RELEASE_ROOT/source/config/xshg_calendar_overrides.yaml}"
UNIVERSE_CONFIG="${ETF_ADMISSION_UNIVERSE_CONFIG:-$RELEASE_ROOT/source/config/universe_memberships.yaml}"
INSTRUMENT_CATALOG="${ETF_ADMISSION_INSTRUMENT_CATALOG:-$RELEASE_ROOT/source/config/instrument_catalog.yaml}"
STATE_ROOT="${ETF_ADMISSION_STATE_ROOT:-${ADMISSION_HOME}/state-v4}"
REPORT_ROOT="${ETF_ADMISSION_REPORT_ROOT:-${ADMISSION_HOME}/reports}"
ALERT_DIR="$STATE_ROOT/alerts"
LOCK_FILE="$STATE_ROOT/daily-paper.flock"
LOCK_DIR="$STATE_ROOT/daily-paper.lock"
LOCK_MODE=""
mkdir -p "$STATE_ROOT/logs" "$ALERT_DIR"

alert() {
  local reason="$1"
  local code="$2"
  local alert_file="$ALERT_DIR/$(date +%Y-%m-%dT%H%M%S)-daily-paper.json"
  local tmp_file="${alert_file}.tmp.$$"
  printf '{"status":"INFRA_OR_DATA_FAILED","reason":"%s","exit_code":%s,"at":"%s"}\n' \
    "$reason" "$code" "$(date -Iseconds)" > "$tmp_file"
  mv -f "$tmp_file" "$alert_file"
}

cleanup_lock() {
  if [ "$LOCK_MODE" = "mkdir" ]; then
    /bin/rm -f "$LOCK_DIR/pid"
    rmdir "$LOCK_DIR" 2>/dev/null || true
  elif [ "$LOCK_MODE" = "flock" ]; then
    exec 9>&- 2>/dev/null || true
  fi
}
trap cleanup_lock EXIT INT TERM

if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "daily paper already running (flock held: $LOCK_FILE)" >&2
    exit 0
  fi
  LOCK_MODE="flock"
  printf '%s\n' "$$" >&9
else
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    if [ -f "$LOCK_DIR/pid" ]; then
      owner="$(sed -n '1p' "$LOCK_DIR/pid" | tr -cd '0-9')"
      if [ -n "$owner" ] && kill -0 "$owner" 2>/dev/null; then
        echo "daily paper already running as pid $owner" >&2
        exit 0
      fi
      /bin/rm -f "$LOCK_DIR/pid" 2>/dev/null || true
    fi
    rmdir "$LOCK_DIR" 2>/dev/null || true
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
      alert "stale_or_conflicting_lock" 2
      exit 2
    fi
  fi
  LOCK_MODE="mkdir"
  printf '%s\n' "$$" > "$LOCK_DIR/pid"
fi

if [ ! -x "$PYTHON" ] || [ ! -x "$CLI" ] || [ ! -f "$CONFIG" ]; then
  alert "release_runtime_incomplete" 2
  exit 2
fi
if ! "$PYTHON" "$RELEASE_ROOT/source/tools/release_integrity.py" verify "$RELEASE_ROOT"; then
  alert "release_integrity_failed" 2
  exit 2
fi
_rel_meta="$("$PYTHON" - "$RELEASE_ROOT/release_manifest.json" <<'PY'
import json, sys
def _reject(tok):
    raise ValueError(f"non-standard JSON constant: {tok}")
raw = json.loads(open(sys.argv[1], encoding="utf-8").read(), parse_constant=_reject)
rid = str(raw.get("release_id") or "").strip()
rsha = str(raw.get("release_sha256") or "").strip()
if not rid or not rsha:
    raise SystemExit("release_manifest.json missing release_id or release_sha256")
print(f"{rid}\t{rsha}")
PY
)"
IFS=$'\t' read -r ETF_ADMISSION_RELEASE_ID ETF_ADMISSION_RELEASE_SHA256 <<< "$_rel_meta"
export ETF_ADMISSION_RELEASE_ID ETF_ADMISSION_RELEASE_SHA256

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

BUNDLE_POINTER="${ETF_ADMISSION_BUNDLE_POINTER:-${ADMISSION_HOME}/data/current_bundle}"
BUNDLE_ROOT="${ETF_ADMISSION_BUNDLE_ROOT:-${ADMISSION_HOME}/data/bundles}"
BOOTSTRAP_BUNDLE="${ETF_ADMISSION_BOOTSTRAP_BUNDLE:-${ETF_ADMISSION_PARQUET_ROOT:-}}"
if [ -f "$BUNDLE_POINTER" ]; then
  ACTIVE_BUNDLE="$(sed -n '1p' "$BUNDLE_POINTER" | tr -d '\r\n')"
else
  ACTIVE_BUNDLE="$BOOTSTRAP_BUNDLE"
fi
if [ -z "$ACTIVE_BUNDLE" ] || [ ! -d "$ACTIVE_BUNDLE" ]; then
  alert "immutable_bundle_missing" 2
  exit 2
fi

if [ "${ETF_ADMISSION_FETCH_DAILY:-1}" = "1" ]; then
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
    update_extra_args=()
    [ -f "$UNIVERSE_CONFIG" ] && update_extra_args+=(--universe-config "$UNIVERSE_CONFIG")
    [ -f "$INSTRUMENT_CATALOG" ] && update_extra_args+=(--catalog "$INSTRUMENT_CATALOG")
    if [ -n "${ETF_ADMISSION_UNIVERSES:-}" ]; then
      read -r -a _target_universes <<< "${ETF_ADMISSION_UNIVERSES}"
      if [ "${#_target_universes[@]}" -gt 0 ]; then
        update_extra_args+=(--universes ${_target_universes[@]+"${_target_universes[@]}"})
      fi
    fi
    "$PYTHON" "$RELEASE_ROOT/source/scripts/update_tencent_etf_bundle.py" \
      --previous "$ACTIVE_BUNDLE" --output-root "$BUNDLE_ROOT" \
      --target-date "$(date +%F)" --pointer "$BUNDLE_POINTER" ${update_extra_args[@]+"${update_extra_args[@]}"}
    fetch_code=$?
    set -e
    [ "$fetch_code" -eq 0 ] && break
    if [ "$attempt" -lt "$update_attempts" ]; then
      sleep "$update_delay"
    fi
    attempt=$((attempt + 1))
  done
  if [ "$fetch_code" -ne 0 ]; then
    echo "daily bundle update not ready; controller will fail closed on the prior bundle" >&2
  elif [ -f "$BUNDLE_POINTER" ]; then
    ACTIVE_BUNDLE="$(sed -n '1p' "$BUNDLE_POINTER" | tr -d '\r\n')"
  fi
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

set +e
perl -e 'alarm 1800; exec @ARGV' "$CLI" daily-paper-run \
  --config "$CONFIG" --target-date auto --state-dir "$STATE_ROOT" \
  --report-dir "$REPORT_ROOT" --project-root "$RELEASE_ROOT/source" \
  --parquet-root "$ACTIVE_BUNDLE" --installed-registry
code=$?
set -e
if [ "$code" -ne 0 ]; then
  alert "daily_controller_failed" "$code"
fi
exit "$code"
