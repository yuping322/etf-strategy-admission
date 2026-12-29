#!/usr/bin/env bash
set -Eeuo pipefail

# Unattended GitHub Actions runner for multi-strategy ETF combo daily paper trading.
# Persists immutable state/reports/active-bundle in the caller-managed state workspace.
export TZ=Asia/Shanghai
export PYTHONDONTWRITEBYTECODE=1

COMBO_NAME=""
CONFIG=""
WORK_ROOT=""
TARGET_DATE="auto"
PYTHON_BIN=""
CLI_BIN=""
CODE_VERSION_TAG="${ETF_ADMISSION_RELEASE_ID:-v2.1.2-paper-combos}"
BOOTSTRAP_DAYS="${ETF_ADMISSION_BOOTSTRAP_DAYS:-760}"
TENCENT_ENDPOINT="${ETF_ADMISSION_TENCENT_ENDPOINT:-https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get}"
SYNC_MACRO="${ETF_ADMISSION_SYNC_MACRO:-0}"
SYNC_NAV="${ETF_ADMISSION_BOOTSTRAP_WITH_NAV:-0}"
USE_INSTALLED_REGISTRY="${ETF_ADMISSION_INSTALLED_REGISTRY:-0}"
MACRO_MODE="${ETF_ADMISSION_MACRO_MODE:-}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --combo|--config|--work-root|--target-date|--python|--cli|--version-tag|--macro-mode)
      if [ "$#" -lt 2 ]; then
        echo "missing value for argument: $1" >&2
        exit 2
      fi
      case "$1" in
        --combo) COMBO_NAME="$2" ;;
        --config) CONFIG="$2" ;;
        --work-root) WORK_ROOT="$2" ;;
        --target-date) TARGET_DATE="$2" ;;
        --python) PYTHON_BIN="$2" ;;
        --cli) CLI_BIN="$2" ;;
        --version-tag) CODE_VERSION_TAG="$2" ;;
        --macro-mode) MACRO_MODE="$2" ;;
      esac
      shift 2
      ;;
    --installed-registry)
      USE_INSTALLED_REGISTRY="1"
      shift 1
      ;;
    --sync-macro)
      SYNC_MACRO="1"
      shift 1
      ;;
    --sync-nav)
      SYNC_NAV="1"
      export ETF_ADMISSION_BOOTSTRAP_WITH_NAV="1"
      shift 1
      ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$COMBO_NAME" ] || [ -z "$CONFIG" ] || [ -z "$WORK_ROOT" ]; then
  echo "usage: $0 --combo NAME --config PATH --work-root DIR [--target-date auto|YYYY-MM-DD|latest_closed]" >&2
  exit 2
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$REPO_ROOT/.venv/bin/python}"
CLI_BIN="${CLI_BIN:-$REPO_ROOT/.venv/bin/etf-admission}"
NOTIFY_SCRIPT="$REPO_ROOT/tools/notify_webhook.py"
UNIVERSE_CONFIG="$REPO_ROOT/config/universe_memberships.yaml"
CATALOG_CONFIG="$REPO_ROOT/config/instrument_catalog.yaml"
export ETF_XSHG_CALENDAR_OVERRIDES="${ETF_XSHG_CALENDAR_OVERRIDES:-$REPO_ROOT/config/xshg_calendar_overrides.yaml}"
export ETF_ADMISSION_RELEASE_ID="$CODE_VERSION_TAG"
ETF_ADMISSION_RELEASE_SHA256="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
export ETF_ADMISSION_RELEASE_SHA256

# Explicitly pass through webhook, DingTalk signing secret, and Telegram chat ID env vars.
export ETF_ADMISSION_WEBHOOK_URL="${ETF_ADMISSION_WEBHOOK_URL:-}"
export ETF_ADMISSION_WEBHOOK_TYPE="${ETF_ADMISSION_WEBHOOK_TYPE:-dingding}"
export ETF_ADMISSION_DINGTALK_WEBHOOK="${ETF_ADMISSION_DINGTALK_WEBHOOK:-}"
export ETF_ADMISSION_DINGTALK_SECRET="${ETF_ADMISSION_DINGTALK_SECRET:-}"
export ETF_ADMISSION_TELEGRAM_CHAT_ID="${ETF_ADMISSION_TELEGRAM_CHAT_ID:-}"

STATE_ROOT="$WORK_ROOT/state"
REPORT_ROOT="$WORK_ROOT/reports"
BUNDLE_ROOT="$WORK_ROOT/bundles"
BUNDLE_POINTER="$WORK_ROOT/current_bundle.txt"
mkdir -p "$STATE_ROOT" "$REPORT_ROOT" "$BUNDLE_ROOT"

RUNTIME_DIR="$(mktemp -d)"
RUNTIME_DIR_PARENT="$(dirname "$RUNTIME_DIR")"
STAGE="init"
NOTIFIED=0
LAST_ERR_LINE=""
LAST_ERR_CMD=""
RESOLVED_TARGET_DATE="$TARGET_DATE"

safe_rm_rf() {
  local target="${1:-}"
  local allowed_prefix="${2:-}"
  if [ -z "$target" ] || [ "$target" = "/" ] || [ "$target" = "." ] || [ "$target" = ".." ]; then
    echo "[${COMBO_NAME}] REFUSING unsafe rm -rf target: '${target}'" >&2
    return 1
  fi
  case "$target" in
    */../*|*/..|../*)
      echo "[${COMBO_NAME}] REFUSING rm -rf target containing '..': '${target}'" >&2
      return 1
      ;;
  esac
  if [ -n "$allowed_prefix" ]; then
    local norm_prefix="${allowed_prefix%/}"
    if [ -z "$norm_prefix" ] || [ "$norm_prefix" = "/" ]; then
      echo "[${COMBO_NAME}] REFUSING rm -rf with unsafe prefix: '${allowed_prefix}'" >&2
      return 1
    fi
    case "$target" in
      "${norm_prefix}/"*) ;;
      *)
        echo "[${COMBO_NAME}] REFUSING rm -rf target outside '${norm_prefix}': '${target}'" >&2
        return 1
        ;;
    esac
  fi
  if [ -d "$target" ]; then
    rm -rf -- "$target"
  fi
}

send_webhook_notification() {
  local level="$1"
  local title="$2"
  local message="$3"
  local has_url="${ETF_ADMISSION_WEBHOOK_URL:-${ETF_ADMISSION_DINGTALK_WEBHOOK:-}}"
  if [ -z "$has_url" ] || [ ! -f "$NOTIFY_SCRIPT" ]; then
    return 0
  fi
  local py_exec="$PYTHON_BIN"
  if [ ! -x "$py_exec" ]; then
    py_exec="$(command -v python3 || true)"
  fi
  [ -n "$py_exec" ] || return 0
  "$py_exec" "$NOTIFY_SCRIPT" --best-effort \
    --level "$level" \
    --title "$title" \
    --message "$message" || true
}

on_err() {
  LAST_ERR_LINE="$1"
  LAST_ERR_CMD="$2"
}

cleanup_and_alert() {
  local rc=$?
  set +e
  if [ "$rc" -ne 0 ] && [ "$NOTIFIED" -eq 0 ]; then
    local fail_msg
    fail_msg="$(printf '## ETF Daily Paper FAILED: `%s`\n\n- **Stage**: `%s`\n- **Exit Code**: `%s`\n- **Line**: `%s`\n- **Code Version**: `%s` (`%s`)\n- **Target Date**: `%s`\n' \
      "$COMBO_NAME" "$STAGE" "$rc" "${LAST_ERR_LINE:-unknown}" "$CODE_VERSION_TAG" "${ETF_ADMISSION_RELEASE_SHA256:0:12}" "${RESOLVED_TARGET_DATE:-$TARGET_DATE}")"
    if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
      printf '%s\n' "$fail_msg" >> "$GITHUB_STEP_SUMMARY" || true
    fi
    send_webhook_notification "error" \
      "[ETF Paper ${COMBO_NAME} FAILED] ${STAGE} (rc=${rc})" \
      "$fail_msg"
    NOTIFIED=1
  fi
  if [ -n "${RUNTIME_DIR:-}" ] && [ -d "$RUNTIME_DIR" ]; then
    safe_rm_rf "$RUNTIME_DIR" "${RUNTIME_DIR_PARENT:-}" || true
  fi
}
trap 'on_err "$LINENO" "$BASH_COMMAND"' ERR
trap cleanup_and_alert EXIT

STAGE="prepare_sources"
RUNTIME_SOURCES="$RUNTIME_DIR/data_sources.yaml"
"$PYTHON_BIN" - "$REPO_ROOT/config/data_sources.yaml" "$RUNTIME_SOURCES" "$TENCENT_ENDPOINT" <<'PY'
import sys, yaml
src, dst, endpoint = sys.argv[1], sys.argv[2], sys.argv[3]
with open(src, encoding="utf-8") as fh:
    doc = yaml.safe_load(fh) or {}
for item in doc.get("sources") or []:
    if item.get("source_id") == "tencent_fqkline":
        item["endpoint"] = endpoint
with open(dst, "w", encoding="utf-8") as fh:
    yaml.safe_dump(doc, fh, sort_keys=False, allow_unicode=True)
PY

TODAY_CST="$(date +%F)"
NOW_HHMM="$(date +%H%M)"
NOW_HHMM_NUM="$((10#$NOW_HHMM))"
# For auto/latest_closed, always target the latest XSHG session whose 15:05 CST
# close cutoff has already passed. This survives GHA schedule delays that slip
# past midnight and avoids asking providers for an unclosed session.
if [[ "$TARGET_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
  FETCH_END="$TARGET_DATE"
elif [ "$TARGET_DATE" = "latest_closed" ] || [ "$TARGET_DATE" = "auto" ]; then
  FETCH_END="$("$PYTHON_BIN" - <<'PY'
import datetime
import pandas as pd
from etf_strategy_admission.data.trading_calendar import sessions

now = pd.Timestamp.now(tz="Asia/Shanghai")
start = (now.normalize() - pd.Timedelta(days=20)).tz_localize(None)
end = now.normalize().tz_localize(None)
sess = sessions(start, end)
closed = []
for ts in sess:
    cutoff = pd.Timestamp(ts.date(), tz="Asia/Shanghai") + pd.Timedelta(hours=15, minutes=5)
    if now >= cutoff:
        closed.append(ts)
if closed:
    print(closed[-1].date().isoformat())
else:
    print((now.date() - datetime.timedelta(days=1)).isoformat())
PY
)"
else
  FETCH_END="$TODAY_CST"
fi
EXPECTED_FETCH_END="$FETCH_END"
BUNDLE_STALE_FALLBACK=0
echo "[${COMBO_NAME}] Resolved FETCH_END=${FETCH_END} (target_date=${TARGET_DATE}, CST ${NOW_HHMM})"
BOOTSTRAP_START="$("$PYTHON_BIN" - "$FETCH_END" "$BOOTSTRAP_DAYS" <<'PY'
import datetime, sys
d = datetime.date.fromisoformat(sys.argv[1]) - datetime.timedelta(days=int(sys.argv[2]))
print(d.isoformat())
PY
)"

PREV_BUNDLE=""
if [ -f "$BUNDLE_POINTER" ]; then
  REL_PREV="$(sed -n '1p' "$BUNDLE_POINTER" | tr -d '\r\n')"
  if [ -n "$REL_PREV" ]; then
    if [ -d "$REL_PREV" ]; then
      PREV_BUNDLE="$REL_PREV"
    elif [ -d "$WORK_ROOT/$REL_PREV" ]; then
      PREV_BUNDLE="$WORK_ROOT/$REL_PREV"
    fi
  fi
fi

# 1. Bootstrap or incrementally update raw_with_adj_factor data bundle
STAGE="bundle_sync"
ACTIVE_BUNDLE=""
if [ -n "$PREV_BUNDLE" ] && [ -f "$PREV_BUNDLE/bundle_manifest.yaml" ]; then
  echo "[${COMBO_NAME}] Updating data bundle incrementally from ${PREV_BUNDLE} (target=${FETCH_END})..."
  TMP_POINTER="$RUNTIME_DIR/pointer.txt"
  fetch_ok=0
  for attempt in 1 2 3; do
    if "$PYTHON_BIN" "$REPO_ROOT/scripts/update_tencent_etf_bundle.py" \
      --previous "$PREV_BUNDLE" \
      --output-root "$BUNDLE_ROOT" \
      --target-date "$FETCH_END" \
      --pointer "$TMP_POINTER" \
      --source-config "$RUNTIME_SOURCES" \
      --universe-config "$UNIVERSE_CONFIG" \
      --catalog "$CATALOG_CONFIG"; then
      fetch_ok=1
      break
    fi
    echo "[${COMBO_NAME}] Incremental update target=${FETCH_END} attempt ${attempt} failed; retrying..." >&2
    sleep $((attempt * 10))
  done
  if [ "$fetch_ok" -eq 1 ] && [ -f "$TMP_POINTER" ]; then
    ACTIVE_BUNDLE="$(sed -n '1p' "$TMP_POINTER" | tr -d '\r\n')"
  else
    BUNDLE_STALE_FALLBACK=1
    echo "[${COMBO_NAME}] Incremental update failed for ${FETCH_END} after retries; falling back to prior verified bundle for fail-closed check." >&2
    ACTIVE_BUNDLE="$PREV_BUNDLE"
  fi
else
  echo "[${COMBO_NAME}] Bootstrapping 2-year raw_with_adj_factor bundle (${BOOTSTRAP_START} ~ ${FETCH_END})..."
  NEW_BUNDLE="$BUNDLE_ROOT/bundle_${FETCH_END}"
  BOOTSTRAP_NAV_ARGS=()
  if [ "${ETF_ADMISSION_BOOTSTRAP_WITH_NAV:-0}" != "1" ]; then
    BOOTSTRAP_NAV_ARGS+=(--skip-nav)
  fi
  safe_rm_rf "$NEW_BUNDLE" "$BUNDLE_ROOT"
  fetch_ok=0
  for attempt in 1 2 3; do
    if "$PYTHON_BIN" "$REPO_ROOT/scripts/fetch_tencent_etf_bundle.py" \
      --output "$NEW_BUNDLE" \
      --start "$BOOTSTRAP_START" \
      --end "$FETCH_END" \
      --source-config "$RUNTIME_SOURCES" \
      --universe-config "$UNIVERSE_CONFIG" \
      --catalog "$CATALOG_CONFIG" \
      --price-basis raw_with_adj_factor \
      "${BOOTSTRAP_NAV_ARGS[@]}"; then
      fetch_ok=1
      break
    fi
    echo "[${COMBO_NAME}] Bootstrap fetch attempt ${attempt} failed; retrying..." >&2
    safe_rm_rf "$NEW_BUNDLE" "$BUNDLE_ROOT"
    sleep $((attempt * 10))
  done
  if [ "$fetch_ok" -ne 1 ]; then
    echo "[${COMBO_NAME}] ERROR: bootstrap data fetch failed after 3 attempts" >&2
    exit 1
  fi
  ACTIVE_BUNDLE="$NEW_BUNDLE"
fi

# Optional: sync Tier-2 macro datasets (macro_bond_yield, index_valuation & macro_fx_usdcny) into active bundle
if [ "$SYNC_MACRO" = "1" ]; then
  STAGE="macro_sync"
  echo "[${COMBO_NAME}] Syncing optional macro datasets into ${ACTIVE_BUNDLE}..."
  macro_timeout=()
  if command -v timeout >/dev/null; then macro_timeout=(timeout 240); fi
  macro_args=()
  if [ -n "$MACRO_MODE" ]; then
    case "$MACRO_MODE" in
      full) ;;
      no-fx) macro_args+=(--skip-fx) ;;
      fx-only) macro_args+=(--fx-only) ;;
      *)
        echo "[${COMBO_NAME}] ERROR: unsupported --macro-mode '${MACRO_MODE}' (expected full|no-fx|fx-only)" >&2
        exit 2
        ;;
    esac
  else
    case "$COMBO_NAME" in
      combo_e_macro_qdii_5) macro_args+=(--skip-fx) ;;
      combo_k_g55_exfi20_gates25) macro_args+=(--fx-only) ;;
    esac
  fi
  macro_ok=0
  for attempt in 1 2 3; do
    if [ "$attempt" -gt 1 ] && { [ "$MACRO_MODE" = "fx-only" ] || [ -z "$MACRO_MODE" -a "$COMBO_NAME" = "combo_k_g55_exfi20_gates25" ]; }; then
      macro_args=(--fx-only --fx-source fred)
    fi
    if "${macro_timeout[@]}" "$PYTHON_BIN" "$REPO_ROOT/scripts/fetch_macro_datasets_akshare.py" \
      --output-dir "$ACTIVE_BUNDLE" "${macro_args[@]}" \
      --refresh-manifest; then
      macro_ok=1
      break
    fi
    echo "[${COMBO_NAME}] Macro dataset sync attempt ${attempt} failed; retrying..." >&2
    sleep $((attempt * 10))
  done
  if [ "$macro_ok" -ne 1 ] && [ "$MACRO_MODE" != "no-fx" ] && ! { [ -z "$MACRO_MODE" ] && [ "$COMBO_NAME" = "combo_e_macro_qdii_5" ]; }; then
    echo "[${COMBO_NAME}] Full macro sync failed; attempting --fx-only (FRED DEXCHUS) fallback..." >&2
    if "${macro_timeout[@]}" "$PYTHON_BIN" "$REPO_ROOT/scripts/fetch_macro_datasets_akshare.py" \
      --output-dir "$ACTIVE_BUNDLE" \
      --fx-only --fx-source fred \
      --refresh-manifest; then
      echo "[${COMBO_NAME}] --fx-only USD/CNY sync succeeded."
    else
      echo "[${COMBO_NAME}] --fx-only fallback also failed." >&2
    fi
  fi
  if [ "$macro_ok" -ne 1 ] && [ -n "$PREV_BUNDLE" ]; then
    echo "[${COMBO_NAME}] Carrying forward prior macro tables if still missing..." >&2
    copied=0
    for tbl in macro_bond_yield.parquet index_valuation.parquet macro_fx_usdcny.parquet; do
      if [ -f "$PREV_BUNDLE/$tbl" ] && [ ! -f "$ACTIVE_BUNDLE/$tbl" ]; then
        cp "$PREV_BUNDLE/$tbl" "$ACTIVE_BUNDLE/$tbl"
        copied=1
      fi
    done
    if [ "$copied" -eq 1 ]; then
      "$PYTHON_BIN" "$REPO_ROOT/scripts/fetch_macro_datasets_akshare.py" \
        --output-dir "$ACTIVE_BUNDLE" --refresh-manifest-only || true
    fi
  fi
fi

# Verify active bundle integrity before running strategies
STAGE="bundle_verify"
"$CLI_BIN" data-bundle-verify --root "$ACTIVE_BUNDLE"

# Persist relative pointer and prune older bundle snapshots to keep state branch compact
ACTIVE_NAME="$(basename "$ACTIVE_BUNDLE")"
_tmp_ptr="${BUNDLE_POINTER}.tmp.$$"
printf 'bundles/%s\n' "$ACTIVE_NAME" > "$_tmp_ptr"
mv -f "$_tmp_ptr" "$BUNDLE_POINTER"
for d in "$BUNDLE_ROOT"/*; do
  [ -d "$d" ] || continue
  if [ "$(basename "$d")" != "$ACTIVE_NAME" ]; then
    safe_rm_rf "$d" "$BUNDLE_ROOT"
  fi
done

# Resolve paper target to the bundle's latest session for latest_closed/auto.
# Fail closed if incremental update fell back to a stale cached bundle that lags EXPECTED_FETCH_END.
# Explicit YYYY-MM-DD stays pinned so fail-closed stale checks remain meaningful.
STAGE="resolve_target_date"
RESOLVED_TARGET_DATE="$TARGET_DATE"
if [ "$TARGET_DATE" = "latest_closed" ] || [ "$TARGET_DATE" = "auto" ]; then
  BUNDLE_MAX_DATE="$("$PYTHON_BIN" - "$ACTIVE_BUNDLE" <<'PY'
import sys, pandas as pd
from pathlib import Path
from etf_strategy_admission.core.parsing import normalize_trade_date
df = pd.read_parquet(Path(sys.argv[1]) / "etf_market_daily.parquet", columns=["trade_date"])
max_dt = normalize_trade_date(df["trade_date"]).max()
if pd.isna(max_dt):
    sys.stderr.write("ERROR: etf_market_daily.parquet has no valid trade_date rows\n")
    sys.exit(1)
print(max_dt.date().isoformat())
PY
)"
  if [ "$BUNDLE_STALE_FALLBACK" -eq 1 ] || [[ "$BUNDLE_MAX_DATE" < "$EXPECTED_FETCH_END" ]]; then
    STAGE="BUNDLE_STALE_FALLBACK"
    RESOLVED_TARGET_DATE="$EXPECTED_FETCH_END"
    echo "[${COMBO_NAME}] ERROR [BUNDLE_STALE_FALLBACK]: expected closed session ${EXPECTED_FETCH_END} could not be fetched (active bundle max trade_date=${BUNDLE_MAX_DATE}); failing closed instead of running stale cached session." >&2
    exit 1
  fi
  RESOLVED_TARGET_DATE="$BUNDLE_MAX_DATE"
  echo "[${COMBO_NAME}] Resolved target_date=${TARGET_DATE} (CST ${NOW_HHMM}) -> ${RESOLVED_TARGET_DATE}"
fi

# 2. Execute daily paper run (also renders HTML report automatically)
STAGE="daily_paper_run"
JOB_JSON="$RUNTIME_DIR/job_manifest.json"
REGISTRY_ARGS=()
if [ "$USE_INSTALLED_REGISTRY" = "1" ] || [ ! -d "$REPO_ROOT/strategies" ]; then
  REGISTRY_ARGS+=(--installed-registry)
fi
set +e
"$CLI_BIN" daily-paper-run \
  --config "$CONFIG" \
  --target-date "$RESOLVED_TARGET_DATE" \
  --state-dir "$STATE_ROOT" \
  --report-dir "$REPORT_ROOT" \
  --parquet-root "$ACTIVE_BUNDLE" \
  --project-root "$REPO_ROOT" \
  ${REGISTRY_ARGS[@]+"${REGISTRY_ARGS[@]}"} > "$JOB_JSON"
RUN_RC=$?
set -e

cat "$JOB_JSON"

# 3. Write GitHub Step Summary & optional webhook notification
STAGE="summary_and_notify"
SUMMARY_MD="$RUNTIME_DIR/summary.md"
TRADE_DATE_TXT="$RUNTIME_DIR/trade_date.txt"
"$PYTHON_BIN" - "$COMBO_NAME" "$CODE_VERSION_TAG" "$ETF_ADMISSION_RELEASE_SHA256" "$JOB_JSON" "$SUMMARY_MD" "$TRADE_DATE_TXT" <<'PY'
import json, sys
from pathlib import Path

combo, tag, sha, job_path, out_path, date_out = sys.argv[1:7]
raw = Path(job_path).read_text(encoding="utf-8").strip()
def _reject(tok):
    raise ValueError(f"non-standard JSON constant: {tok}")
try:
    m = json.loads(raw, parse_constant=_reject) if raw else {}
except Exception:
    m = {"status": "PARSE_ERROR", "raw": raw[:500]}

status = m.get("status", "UNKNOWN")
trade_date = m.get("trade_date") or m.get("date") or "N/A"
pf = m.get("portfolio") or {}
pf_id = pf.get("portfolio_id", combo)
pf_status = pf.get("status", status)
pf_action = pf.get("action", "")
breaches = (
    pf.get("breach_count")
    if pf.get("breach_count") is not None
    else len(pf.get("breaches") or [])
)
targets = pf.get("target_weights") or {}
pf_status_str = f"`{pf_status}` / `{pf_action}`" if pf_action else f"`{pf_status}`"
lines = [
    f"## ETF Daily Paper: `{combo}` (`{pf_id}`)",
    "",
    f"- **Code Version**: `{tag}` (`{sha[:12]}`)",
    f"- **Trade Date**: `{trade_date}`",
    f"- **Job Status**: `{status}` | **Portfolio Status**: {pf_status_str} | **Risk Breaches**: `{breaches}`",
    f"- **Job ID**: `{m.get('job_id', 'N/A')}`",
]
if pf.get("settlement_date"):
    lines.append(f"- **Settled Date**: `{pf.get('settlement_date')}`")
if targets:
    lines.append("")
    lines.append("### Target Portfolio Weights (Next Open)")
    lines.append("| Security | Target Weight |")
    lines.append("| :--- | ---: |")
    for code, w in sorted(targets.items(), key=lambda kv: -float(kv[1])):
        lines.append(f"| `{code}` | {float(w)*100:.2f}% |")
strats = m.get("strategies") or []
if strats:
    lines.append("")
    lines.append("### Sub-Strategies")
    lines.append("| Strategy | Version | Status | Action |")
    lines.append("| :--- | :--- | :--- | :--- |")
    for s in strats:
        action = s.get("action") or s.get("intent_status") or "N/A"
        lines.append(
            f"| `{s.get('strategy_id')}` | `{s.get('version')}` | `{s.get('status')}` | `{action}` |"
        )
Path(out_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
Path(date_out).write_text(str(trade_date), encoding="utf-8")
PY

if [ -n "${GITHUB_STEP_SUMMARY:-}" ] && [ -f "$SUMMARY_MD" ]; then
  cat "$SUMMARY_MD" >> "$GITHUB_STEP_SUMMARY"
fi

SUMMARY_TRADE_DATE="$(cat "$TRADE_DATE_TXT" 2>/dev/null || echo "$RESOLVED_TARGET_DATE")"
[ "$SUMMARY_TRADE_DATE" = "N/A" ] && SUMMARY_TRADE_DATE="$RESOLVED_TARGET_DATE"

LEVEL="info"
[ "$RUN_RC" -ne 0 ] && LEVEL="error"
send_webhook_notification "$LEVEL" \
  "[ETF Paper ${COMBO_NAME}] ${SUMMARY_TRADE_DATE} (${CODE_VERSION_TAG})" \
  "$(cat "$SUMMARY_MD")"
NOTIFIED=1

exit "$RUN_RC"
