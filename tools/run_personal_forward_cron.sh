#!/bin/bash
set -euo pipefail

# Unattended personal-paper controller. It never asks for a human approval;
# every decision is generated from immutable technical evidence. Any missing,
# stale or inconsistent input fails closed, emits an alert artifact, and
# pushes an optional webhook notification (default: DingTalk).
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
NOTIFY_SCRIPT="$RELEASE_ROOT/source/tools/notify_webhook.py"
CONFIG="$RELEASE_ROOT/source/config/personal_forward.yaml"
if [ -n "${ETF_ADMISSION_PAPER_CONFIG:-}" ]; then
  CONFIG="$ETF_ADMISSION_PAPER_CONFIG"
fi
export ETF_XSHG_CALENDAR_OVERRIDES="${ETF_XSHG_CALENDAR_OVERRIDES:-$RELEASE_ROOT/source/config/xshg_calendar_overrides.yaml}"
SOURCE_CONFIG="$RELEASE_ROOT/source/config/data_sources.yaml"
UNIVERSE_CONFIG="$RELEASE_ROOT/source/config/universe_memberships.yaml"
CATALOG_CONFIG="$RELEASE_ROOT/source/config/instrument_catalog.yaml"
STATE_ROOT="${ETF_ADMISSION_PERSONAL_STATE_ROOT:-${ADMISSION_HOME}/personal-state-v4}"
REPORT_ROOT="${ETF_ADMISSION_PERSONAL_REPORT_ROOT:-${ADMISSION_HOME}/personal-reports-v4}"
CRON_LOG="${ETF_ADMISSION_CRON_LOG:-$STATE_ROOT/logs/cron.log}"
ALERT_DIR="$STATE_ROOT/alerts"
LOCK_FILE="$STATE_ROOT/personal-forward.flock"
LOCK_DIR="$STATE_ROOT/personal-forward.lock"
TECHNICAL_ROOT="${ETF_ADMISSION_TECHNICAL_EVIDENCE_ROOT:-${ADMISSION_HOME}/personal-evidence}"
BUNDLE_POINTER="${ETF_ADMISSION_BUNDLE_POINTER:-${ADMISSION_HOME}/data/current_bundle}"
BUNDLE_ROOT="${ETF_ADMISSION_BUNDLE_ROOT:-${ADMISSION_HOME}/data/bundles}"
PREVIOUS_BUNDLE="${ETF_ADMISSION_PREVIOUS_BUNDLE:-}"
CANDIDATE_REPORT="${ETF_ADMISSION_CANDIDATE_REPORT:-}"
TRIAL_CENSUS="${ETF_ADMISSION_TRIAL_CENSUS:-}"
BASELINE_RUN="${ETF_ADMISSION_BASELINE_RUN:-}"
mkdir -p "$STATE_ROOT/logs" "$ALERT_DIR" "$TECHNICAL_ROOT"
if [ -z "$PREVIOUS_BUNDLE" ] && [ -f "$BUNDLE_POINTER" ]; then
  PREVIOUS_BUNDLE="$(sed -n '1p' "$BUNDLE_POINTER" | tr -d '\r\n')"
fi

ALERT_SENT=0
STAGE="init"
PREP_OUTPUT=""
LOCK_MODE=""

notify_webhook() {
  local has_url="${ETF_ADMISSION_WEBHOOK_URL:-${ETF_ADMISSION_DINGTALK_WEBHOOK:-}}"
  if [ -n "$has_url" ] && [ -x "$PYTHON" ] && [ -f "$NOTIFY_SCRIPT" ]; then
    "$PYTHON" "$NOTIFY_SCRIPT" --best-effort "$@" || true
  fi
}

ping_heartbeat() {
  local outcome="$1"
  if [ -z "${ETF_ADMISSION_HEARTBEAT_URL:-}" ]; then
    return 0
  fi
  if [ "$outcome" = "fail" ]; then
    curl --max-time 10 -fsS "${ETF_ADMISSION_HEARTBEAT_URL%/}/fail" >/dev/null 2>&1 || true
  else
    curl --max-time 10 -fsS "$ETF_ADMISSION_HEARTBEAT_URL" >/dev/null 2>&1 || true
  fi
}

alert() {
  local reason="$1"
  local code="$2"
  local ts
  ts="$(date -Iseconds)"
  local alert_file="$ALERT_DIR/$(date +%Y-%m-%dT%H%M%S)-personal-forward.json"
  if [ -x "$PYTHON" ]; then
    "$PYTHON" - "$reason" "$code" "$ts" "$STAGE" "$alert_file" <<'PY' || true
import json, os, pathlib, sys, tempfile
payload = {
    "status": "AUTOMATED_FORWARD_BLOCKED",
    "reason": sys.argv[1],
    "exit_code": int(sys.argv[2]) if sys.argv[2].isdigit() else sys.argv[2],
    "stage": sys.argv[4],
    "at": sys.argv[3],
}
target = pathlib.Path(sys.argv[5])
fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
tmp_path = pathlib.Path(tmp_name)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, allow_nan=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, target)
except BaseException:
    tmp_path.unlink(missing_ok=True)
    raise
PY
  else
    printf '{"status":"AUTOMATED_FORWARD_BLOCKED","reason":"%s","exit_code":%s,"stage":"%s","at":"%s"}\n' \
      "$reason" "$code" "$STAGE" "$ts" > "$alert_file"
  fi
  ALERT_SENT=1
  local alert_msg
  alert_msg="$(printf '### ETF 模拟盘告警\n- **阶段**: `%s`\n- **原因**: `%s`\n- **退出码**: `%s`\n- **时间**: `%s`\n- **状态目录**: `%s`' "$STAGE" "$reason" "$code" "$ts" "$STATE_ROOT")"
  local log_args=()
  [ -f "$CRON_LOG" ] && log_args+=(--log-file "$CRON_LOG" --tail-lines 20)
  notify_webhook --level error \
    --title "[ETF Paper ALERT] ${reason}" \
    --message "$alert_msg" ${log_args[@]+"${log_args[@]}"}
  ping_heartbeat "fail"
}

cleanup_and_trap() {
  local rc=$?
  set +e
  if [ "$rc" -ne 0 ] && [ "$ALERT_SENT" -eq 0 ]; then
    alert "unhandled_exit_at_${STAGE}" "$rc"
  fi
  [ -n "$PREP_OUTPUT" ] && rm -f "$PREP_OUTPUT"
  if [ "$LOCK_MODE" = "mkdir" ]; then
    /bin/rm -f "$LOCK_DIR/pid"
    rmdir "$LOCK_DIR" 2>/dev/null || true
  elif [ "$LOCK_MODE" = "flock" ]; then
    exec 9>&- 2>/dev/null || true
  fi
}
trap cleanup_and_trap EXIT INT TERM

STAGE="lock"
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "personal forward already running (flock held: $LOCK_FILE)" >&2
    exit 0
  fi
  LOCK_MODE="flock"
  printf '%s\n' "$$" >&9
else
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    if [ -f "$LOCK_DIR/pid" ]; then
      owner="$(sed -n '1p' "$LOCK_DIR/pid" | tr -cd '0-9')"
      if [ -n "$owner" ] && kill -0 "$owner" 2>/dev/null; then
        echo "personal forward already running as pid $owner" >&2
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

STAGE="release_integrity"
if [ ! -x "$PYTHON" ] || [ ! -x "$CLI" ] || [ ! -f "$CONFIG" ] || [ ! -f "$SOURCE_CONFIG" ]; then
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

STAGE="data_source_verify"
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

STAGE="bundle_update"
source_update_failed=0
fetch_code=0
if [ "${ETF_ADMISSION_FETCH_DAILY:-1}" = "1" ]; then
  if [ -z "$PREVIOUS_BUNDLE" ] || [ ! -d "$PREVIOUS_BUNDLE" ]; then
    alert "previous_bundle_missing_for_update" 2
    exit 2
  fi
  mkdir -p "$BUNDLE_ROOT"
  update_attempts="${ETF_ADMISSION_UPDATE_ATTEMPTS:-3}"
  case "$update_attempts" in
    ''|*[!0-9]*) update_attempts=3 ;;
  esac
  [ "$update_attempts" -ge 1 ] || update_attempts=1
  update_delay="${ETF_ADMISSION_UPDATE_RETRY_DELAY_SECONDS:-60}"
  attempt=1
  fetch_code=1
  update_extra_args=()
  [ -f "$UNIVERSE_CONFIG" ] && update_extra_args+=(--universe-config "$UNIVERSE_CONFIG")
  [ -f "$CATALOG_CONFIG" ] && update_extra_args+=(--catalog "$CATALOG_CONFIG")
  if [ -n "${ETF_ADMISSION_UNIVERSES:-}" ]; then
    read -r -a _target_universes <<< "${ETF_ADMISSION_UNIVERSES}"
    if [ "${#_target_universes[@]}" -gt 0 ]; then
      update_extra_args+=(--universes ${_target_universes[@]+"${_target_universes[@]}"})
    fi
  fi
  while [ "$attempt" -le "$update_attempts" ]; do
    set +e
    "$PYTHON" "$RELEASE_ROOT/source/scripts/update_tencent_etf_bundle.py" \
      --previous "$PREVIOUS_BUNDLE" --output-root "$BUNDLE_ROOT" \
      --target-date "$(date +%F)" --pointer "$BUNDLE_POINTER" \
      --source-config "$SOURCE_CONFIG" ${update_extra_args[@]+"${update_extra_args[@]}"}
    fetch_code=$?
    set -e
    [ "$fetch_code" -eq 0 ] && break
    if [ "$attempt" -lt "$update_attempts" ]; then
      sleep "$update_delay"
    fi
    attempt=$((attempt + 1))
  done
  if [ "$fetch_code" -ne 0 ]; then
    source_update_failed=1
    echo "personal bundle update failed after $update_attempts attempts; controller will fail closed on the prior bundle" >&2
  fi
fi

STAGE="bundle_and_registry_verify"
if [ ! -f "$BUNDLE_POINTER" ]; then
  alert "immutable_bundle_pointer_missing" 2
  exit 2
fi
ACTIVE_BUNDLE="$(sed -n '1p' "$BUNDLE_POINTER" | tr -d '\r\n')"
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

STAGE="evidence_prepare"
for required in "$CANDIDATE_REPORT" "$TRIAL_CENSUS" "$BASELINE_RUN"; do
  if [ -z "$required" ] || [ ! -f "$required" ]; then
    alert "automated_evidence_input_missing" 2
    exit 2
  fi
done

PREP_OUTPUT="$(mktemp)"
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
EVIDENCE_SET="$($PYTHON -c 'import json,sys; _r=lambda k: (_ for _ in ()).throw(ValueError(k)); print(json.load(open(sys.argv[1], encoding="utf-8"), parse_constant=_r)["evidence_set"])' "$PREP_OUTPUT")"
if [ ! -f "$EVIDENCE_SET" ]; then
  alert "technical_evidence_set_missing" 2
  exit 2
fi

STAGE="daily_paper_run"
set +e
perl -e 'alarm 1800; exec @ARGV' "$CLI" daily-paper-run \
  --config "$CONFIG" --technical-evidence-set "$EVIDENCE_SET" \
  --target-date auto --state-dir "$STATE_ROOT" --report-dir "$REPORT_ROOT" \
  --project-root "$RELEASE_ROOT/source" --parquet-root "$ACTIVE_BUNDLE" \
  --installed-registry
code=$?
set -e

STAGE="periodic_review"
REVIEW_ROOT="$STATE_ROOT/reviews"
SKIP_PERIODIC_REVIEW=0
if [ "$code" -ne 0 ]; then
  SKIP_PERIODIC_REVIEW=1
else
  LATEST_JOB_FOR_REVIEW="$($PYTHON -c '
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
manifests = list(root.glob("job_id=*/manifest.json"))
if manifests:
    latest = max(manifests, key=lambda p: p.stat().st_mtime)
    try:
        print(json.load(open(latest, encoding="utf-8"), parse_constant=lambda k: (_ for _ in ()).throw(ValueError(k))).get("status", ""))
    except Exception:
        print("CORRUPT_MANIFEST")
' "$STATE_ROOT/jobs" 2>/dev/null || printf '%s' "CORRUPT_MANIFEST")"
  if [ "$LATEST_JOB_FOR_REVIEW" = "NO_NEW_SESSION" ] || [ "$LATEST_JOB_FOR_REVIEW" = "DATA_BLOCKED" ] || [ "$LATEST_JOB_FOR_REVIEW" = "CORRUPT_MANIFEST" ]; then
    SKIP_PERIODIC_REVIEW=1
  fi
fi
if [ "$SKIP_PERIODIC_REVIEW" -eq 0 ]; then
ENABLED_STRATEGIES="$($PYTHON -c '
import sys, yaml
cfg = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
for item in cfg.get("strategies") or []:
    if item.get("enabled", True) and str(item.get("run_state", "")).upper() != "DISABLED":
        print(f"{item[\"strategy_id\"]}\t{item[\"version\"]}")
' "$CONFIG")"

EVIDENCE_IDENTITY="$($PYTHON -c '
import json, sys
raw = json.load(open(sys.argv[1], encoding="utf-8"), parse_constant=lambda k: (_ for _ in ()).throw(ValueError(k)))
print(f"{raw.get(\"strategy_id\", \"\")}\t{raw.get(\"strategy_version\", \"\")}")
' "$EVIDENCE_SET" 2>/dev/null || true)"

while IFS=$'\t' read -r sid ver; do
  [ -z "$sid" ] && continue
  REVIEW_ID="personal_forward_review_${sid}_${ver}_$(date +%F)_${ETF_ADMISSION_RELEASE_SHA256:0:12}"
  if [ ! -d "$REVIEW_ROOT/$REVIEW_ID" ]; then
    ev_args=()
    if [ "${sid}	${ver}" = "$EVIDENCE_IDENTITY" ]; then
      ev_args+=(--technical-evidence-set "$EVIDENCE_SET")
    fi
    set +e
    "$CLI" forward-periodic-review \
      --book-root "$STATE_ROOT/paper" \
      --job-root "$STATE_ROOT/jobs" \
      --strategy-id "$sid" --version "$ver" \
      --output-root "$REVIEW_ROOT" --run-id "$REVIEW_ID" \
      ${ev_args[@]+"${ev_args[@]}"}
    review_code=$?
    set -e
    if [ "$review_code" -ne 0 ]; then
      alert "automated_forward_review_failed:${sid}/${ver}" "$review_code"
      code="$review_code"
    fi
  fi
done <<< "$ENABLED_STRATEGIES"

PORTFOLIO_ID="$($PYTHON -c '
import pathlib, sys, yaml
cfg_path = pathlib.Path(sys.argv[1])
cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
pp = cfg.get("portfolio_policy")
if pp:
    pp_path = pathlib.Path(str(pp))
    if not pp_path.is_absolute():
        cand = (cfg_path.parent / pp_path).resolve()
        pp_path = cand if cand.is_file() else (cfg_path.parent.parent / pp_path).resolve()
    if pp_path.is_file():
        pol = yaml.safe_load(pp_path.read_text(encoding="utf-8")) or {}
        print(pol.get("portfolio_id", ""))
' "$CONFIG" 2>/dev/null || true)"

if [ -n "$PORTFOLIO_ID" ] && [ -d "$STATE_ROOT/portfolio/strategy_id=$PORTFOLIO_ID" ]; then
  P_REVIEW_ID="portfolio_forward_review_${PORTFOLIO_ID}_$(date +%F)_${ETF_ADMISSION_RELEASE_SHA256:0:12}"
  if [ ! -d "$REVIEW_ROOT/$P_REVIEW_ID" ]; then
    set +e
    "$CLI" forward-periodic-review \
      --book-type portfolio \
      --book-root "$STATE_ROOT/portfolio" \
      --job-root "$STATE_ROOT/jobs" \
      --strategy-id "$PORTFOLIO_ID" --version "portfolio_v1" \
      --output-root "$REVIEW_ROOT" --run-id "$P_REVIEW_ID" \
      --technical-evidence-set "$EVIDENCE_SET"
    p_review_code=$?
    set -e
    if [ "$p_review_code" -ne 0 ]; then
      alert "automated_portfolio_review_failed:${PORTFOLIO_ID}" "$p_review_code"
      code="$p_review_code"
    fi
  fi
fi

fi

STAGE="notify_and_heartbeat"
if [ "$source_update_failed" -eq 1 ]; then
  alert "data_source_update_failed" "$fetch_code"
elif [ "$code" -ne 0 ]; then
  alert "daily_personal_forward_failed" "$code"
else
  CAL_WARNING="$($PYTHON -c '
import datetime, pathlib, sys, yaml
p = pathlib.Path(sys.argv[1])
if p.is_file():
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    end_s = raw.get("coverage_end")
    if end_s:
        end_d = datetime.date.fromisoformat(str(end_s))
        days_left = (end_d - datetime.date.today()).days
        if days_left < 60:
            print(f"[WARNING] XSHG 日历覆写将在 {days_left} 天后到期 ({end_s})")
' "$ETF_XSHG_CALENDAR_OVERRIDES" 2>/dev/null || true)"
  LATEST_JOB_MANIFEST="$($PYTHON -c '
import pathlib, sys
root = pathlib.Path(sys.argv[1])
manifests = list(root.glob("job_id=*/manifest.json"))
if manifests:
    print(max(manifests, key=lambda p: p.stat().st_mtime))
' "$STATE_ROOT/jobs")"
  if [ -n "$LATEST_JOB_MANIFEST" ] && [ -f "$LATEST_JOB_MANIFEST" ]; then
    JOB_STATUS="$($PYTHON -c 'import json,sys; _r=lambda k: (_ for _ in ()).throw(ValueError(k)); print(json.load(open(sys.argv[1], encoding="utf-8"), parse_constant=_r).get("status", ""))' "$LATEST_JOB_MANIFEST" 2>/dev/null || true)"
    if [ "$JOB_STATUS" != "NO_NEW_SESSION" ] || [ "${ETF_ADMISSION_NOTIFY_HOLIDAY:-0}" = "1" ]; then
      warn_args=()
      [ -n "$CAL_WARNING" ] && warn_args+=(--calendar-warning "$CAL_WARNING")
      notify_webhook --level info --job-manifest "$LATEST_JOB_MANIFEST" ${warn_args[@]+"${warn_args[@]}"}
    fi
  fi
  ping_heartbeat "ok"
fi
exit "$code"
