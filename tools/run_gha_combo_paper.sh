#!/usr/bin/env bash
set -euo pipefail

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
CODE_VERSION_TAG="${ETF_ADMISSION_RELEASE_ID:-v2.1.0-paper-combos}"
BOOTSTRAP_DAYS="${ETF_ADMISSION_BOOTSTRAP_DAYS:-760}"
TENCENT_ENDPOINT="${ETF_ADMISSION_TENCENT_ENDPOINT:-https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --combo) COMBO_NAME="$2"; shift 2 ;;
    --config) CONFIG="$2"; shift 2 ;;
    --work-root) WORK_ROOT="$2"; shift 2 ;;
    --target-date) TARGET_DATE="$2"; shift 2 ;;
    --python) PYTHON_BIN="$2"; shift 2 ;;
    --cli) CLI_BIN="$2"; shift 2 ;;
    --version-tag) CODE_VERSION_TAG="$2"; shift 2 ;;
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
export ETF_ADMISSION_RELEASE_SHA256="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"

STATE_ROOT="$WORK_ROOT/state"
REPORT_ROOT="$WORK_ROOT/reports"
BUNDLE_ROOT="$WORK_ROOT/bundles"
BUNDLE_POINTER="$WORK_ROOT/current_bundle.txt"
mkdir -p "$STATE_ROOT" "$REPORT_ROOT" "$BUNDLE_ROOT"

RUNTIME_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "$RUNTIME_DIR"
}
trap cleanup EXIT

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
if [[ "$TARGET_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
  FETCH_END="$TARGET_DATE"
elif [ "$TARGET_DATE" = "latest_closed" ] && [ "$NOW_HHMM" -lt 1505 ]; then
  FETCH_END="$("$PYTHON_BIN" - "$TODAY_CST" <<'PY'
import datetime, sys
print((datetime.date.fromisoformat(sys.argv[1]) - datetime.timedelta(days=1)).isoformat())
PY
)"
else
  FETCH_END="$TODAY_CST"
fi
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
    echo "[${COMBO_NAME}] Incremental update attempt ${attempt} failed; retrying..." >&2
    sleep $((attempt * 10))
  done
  if [ "$fetch_ok" -eq 1 ] && [ -f "$TMP_POINTER" ]; then
    ACTIVE_BUNDLE="$(sed -n '1p' "$TMP_POINTER" | tr -d '\r\n')"
  else
    echo "[${COMBO_NAME}] Incremental update failed after 3 attempts; falling back to prior verified bundle for fail-closed check." >&2
    ACTIVE_BUNDLE="$PREV_BUNDLE"
  fi
else
  echo "[${COMBO_NAME}] Bootstrapping 2-year raw_with_adj_factor bundle (${BOOTSTRAP_START} ~ ${FETCH_END})..."
  NEW_BUNDLE="$BUNDLE_ROOT/bundle_${FETCH_END}"
  rm -rf "$NEW_BUNDLE"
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
      --skip-nav; then
      fetch_ok=1
      break
    fi
    echo "[${COMBO_NAME}] Bootstrap fetch attempt ${attempt} failed; retrying..." >&2
    rm -rf "$NEW_BUNDLE"
    sleep $((attempt * 10))
  done
  if [ "$fetch_ok" -ne 1 ]; then
    echo "[${COMBO_NAME}] ERROR: bootstrap data fetch failed after 3 attempts" >&2
    exit 1
  fi
  ACTIVE_BUNDLE="$NEW_BUNDLE"
fi

# Verify active bundle integrity before running strategies
"$CLI_BIN" data-bundle-verify --root "$ACTIVE_BUNDLE"

# Persist relative pointer and prune older bundle snapshots to keep state branch compact
ACTIVE_NAME="$(basename "$ACTIVE_BUNDLE")"
printf 'bundles/%s\n' "$ACTIVE_NAME" > "$BUNDLE_POINTER"
for d in "$BUNDLE_ROOT"/*; do
  [ -d "$d" ] || continue
  if [ "$(basename "$d")" != "$ACTIVE_NAME" ]; then
    rm -rf "$d"
  fi
done

# Resolve optional latest_closed target date (used only on explicit manual dispatch)
RESOLVED_TARGET_DATE="$TARGET_DATE"
if [ "$TARGET_DATE" = "latest_closed" ]; then
  RESOLVED_TARGET_DATE="$("$PYTHON_BIN" - "$ACTIVE_BUNDLE" <<'PY'
import sys, pandas as pd
from pathlib import Path
df = pd.read_parquet(Path(sys.argv[1]) / "etf_market_daily.parquet", columns=["trade_date"])
print(pd.to_datetime(df["trade_date"]).max().date().isoformat())
PY
)"
  echo "[${COMBO_NAME}] Resolved target_date=latest_closed -> ${RESOLVED_TARGET_DATE}"
fi

# 2. Execute daily paper run (also renders HTML report automatically)
JOB_JSON="$RUNTIME_DIR/job_manifest.json"
set +e
"$CLI_BIN" daily-paper-run \
  --config "$CONFIG" \
  --target-date "$RESOLVED_TARGET_DATE" \
  --state-dir "$STATE_ROOT" \
  --report-dir "$REPORT_ROOT" \
  --parquet-root "$ACTIVE_BUNDLE" \
  --project-root "$REPO_ROOT" > "$JOB_JSON"
RUN_RC=$?
set -e

cat "$JOB_JSON"

# 3. Write GitHub Step Summary & optional webhook notification
SUMMARY_MD="$RUNTIME_DIR/summary.md"
"$PYTHON_BIN" - "$COMBO_NAME" "$CODE_VERSION_TAG" "$ETF_ADMISSION_RELEASE_SHA256" "$JOB_JSON" "$SUMMARY_MD" <<'PY'
import json, sys
from pathlib import Path

combo, tag, sha, job_path, out_path = sys.argv[1:6]
raw = Path(job_path).read_text(encoding="utf-8").strip()
try:
    m = json.loads(raw) if raw else {}
except Exception:
    m = {"status": "PARSE_ERROR", "raw": raw[:500]}

status = m.get("status", "UNKNOWN")
trade_date = m.get("date", "N/A")
pf = m.get("portfolio") or {}
pf_id = pf.get("portfolio_id", combo)
pf_status = pf.get("status", status)
breaches = (
    pf.get("breach_count")
    if pf.get("breach_count") is not None
    else len(pf.get("breaches") or [])
)
targets = pf.get("target_weights") or {}
lines = [
    f"## ETF Daily Paper: `{combo}` (`{pf_id}`)",
    "",
    f"- **Code Version**: `{tag}` (`{sha[:12]}`)",
    f"- **Trade Date**: `{trade_date}`",
    f"- **Job Status**: `{status}` | **Portfolio Status**: `{pf_status}` | **Risk Breaches**: `{breaches}`",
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
    lines.append("| Strategy | Version | Status | Intent Status |")
    lines.append("| :--- | :--- | :--- | :--- |")
    for s in strats:
        lines.append(
            f"| `{s.get('strategy_id')}` | `{s.get('version')}` | `{s.get('status')}` | `{s.get('intent_status', '')}` |"
        )
Path(out_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
PY

if [ -n "${GITHUB_STEP_SUMMARY:-}" ] && [ -f "$SUMMARY_MD" ]; then
  cat "$SUMMARY_MD" >> "$GITHUB_STEP_SUMMARY"
fi

if [ -n "${ETF_ADMISSION_WEBHOOK_URL:-${ETF_ADMISSION_DINGTALK_WEBHOOK:-}}" ] && [ -f "$NOTIFY_SCRIPT" ]; then
  LEVEL="info"
  [ "$RUN_RC" -ne 0 ] && LEVEL="error"
  "$PYTHON_BIN" "$NOTIFY_SCRIPT" --best-effort \
    --level "$LEVEL" \
    --title "[ETF Paper ${COMBO_NAME}] ${RESOLVED_TARGET_DATE} (${CODE_VERSION_TAG})" \
    --message "$(cat "$SUMMARY_MD")" || true
fi

exit "$RUN_RC"
