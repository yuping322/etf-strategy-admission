#!/bin/bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ADMISSION_HOME="${ETF_ADMISSION_HOME:-$HOME/.etf-strategy-admission}"
RELEASE_ROOT="${ETF_ADMISSION_RELEASE_ROOT:-${ADMISSION_HOME}/releases}"
RELEASE_ID="${ETF_ADMISSION_RELEASE_ID:-$(date -u +%Y%m%dT%H%M%SZ)-workspace}"
if [[ ! "$RELEASE_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || [[ "$RELEASE_ID" == *..* ]]; then
  echo "invalid ETF_ADMISSION_RELEASE_ID (allowed [A-Za-z0-9._-], no '..'): $RELEASE_ID" >&2
  exit 2
fi
TARGET="$RELEASE_ROOT/$RELEASE_ID"
LATEST_WHEEL_DIR=""
shopt -s nullglob
_wheel_candidates=("$REPO_ROOT"/var/evidence/strategy_wheels_release_*)
shopt -u nullglob
if [ "${#_wheel_candidates[@]}" -gt 0 ]; then
  LATEST_WHEEL_DIR="$(printf '%s\n' "${_wheel_candidates[@]}" | sort -r | sed -n '1p')"
fi
STRATEGY_WHEEL_SOURCE="${ETF_ADMISSION_STRATEGY_WHEEL_DIR:-${LATEST_WHEEL_DIR:-$REPO_ROOT/var/evidence/strategy_wheels_release_20260801}}"
RUNTIME_BASE_VENV="${ETF_ADMISSION_RUNTIME_BASE_VENV:-}"

if [ -e "$TARGET" ]; then
  echo "release already exists: $TARGET" >&2
  exit 2
fi
mkdir -p "$RELEASE_ROOT"
BUILD_ROOT="$(mktemp -d "$RELEASE_ROOT/.${RELEASE_ID}.staging.XXXXXX")"
cleanup() {
  rm -rf "$BUILD_ROOT"
}
trap cleanup EXIT
mkdir -p "$BUILD_ROOT/source/tools" "$BUILD_ROOT/source/scripts" "$BUILD_ROOT/wheels/core" "$BUILD_ROOT/wheels/strategies"
ANALYSIS_V2_ARTIFACT="${ETF_ADMISSION_ANALYSIS_V2_ARTIFACT:-$REPO_ROOT/var/evidence/analysis_v2_exact_wheel_20260801/analysis_v2-2.0.1-py3-none-any.whl}"
if [ ! -f "$ANALYSIS_V2_ARTIFACT" ]; then
  echo "locked analysis_v2 wheel is missing: $ANALYSIS_V2_ARTIFACT" >&2
  exit 2
fi
if [ ! -d "$STRATEGY_WHEEL_SOURCE" ]; then
  echo "locked strategy wheel directory is missing: $STRATEGY_WHEEL_SOURCE" >&2
  exit 2
fi
/usr/bin/rsync -a --exclude '__pycache__' --exclude '*.pyc' "$REPO_ROOT/src" "$BUILD_ROOT/source/"
/usr/bin/rsync -a --exclude '__pycache__' --exclude '*.pyc' "$REPO_ROOT/config" "$BUILD_ROOT/source/"
if [ -d "$REPO_ROOT/strategies" ]; then
  /usr/bin/rsync -a --exclude '__pycache__' --exclude '*.pyc' "$REPO_ROOT/strategies" "$BUILD_ROOT/source/"
fi
/usr/bin/rsync -a --exclude '__pycache__' --exclude '*.pyc' "$REPO_ROOT/dependency" "$BUILD_ROOT/source/"
cp "$REPO_ROOT/pyproject.toml" "$REPO_ROOT/uv.lock" "$BUILD_ROOT/source/"
cp "$REPO_ROOT/tools/run_daily_paper_cron.sh" "$BUILD_ROOT/source/tools/"
cp "$REPO_ROOT/tools/run_personal_forward_cron.sh" "$BUILD_ROOT/source/tools/"
cp "$REPO_ROOT/tools/install_personal_forward_crontab.sh" "$BUILD_ROOT/source/tools/"
cp "$REPO_ROOT/tools/release_integrity.py" "$BUILD_ROOT/source/tools/"
cp "$REPO_ROOT/tools/notify_webhook.py" "$BUILD_ROOT/source/tools/"
if [ -f "$REPO_ROOT/tools/refresh_strategy_wheels.sh" ]; then
  cp "$REPO_ROOT/tools/refresh_strategy_wheels.sh" "$BUILD_ROOT/source/tools/"
fi
cp "$REPO_ROOT/scripts/fetch_tencent_etf_bundle.py" "$BUILD_ROOT/source/scripts/"
cp "$REPO_ROOT/scripts/update_tencent_etf_bundle.py" "$BUILD_ROOT/source/scripts/"

uv build --wheel --out-dir "$BUILD_ROOT/wheels/core" "$REPO_ROOT" >/dev/null
cp "$ANALYSIS_V2_ARTIFACT" "$BUILD_ROOT/wheels/core/"
strategy_wheel_count=0
for wheel in "$STRATEGY_WHEEL_SOURCE"/*.whl; do
  [ -f "$wheel" ] || continue
  cp "$wheel" "$BUILD_ROOT/wheels/strategies/"
  strategy_wheel_count=$((strategy_wheel_count + 1))
done
if [ "$strategy_wheel_count" -eq 0 ]; then
  echo "locked strategy wheel directory is empty: $STRATEGY_WHEEL_SOURCE" >&2
  exit 2
fi
if [ -n "$RUNTIME_BASE_VENV" ]; then
  if [ ! -x "$RUNTIME_BASE_VENV/bin/etf-admission" ]; then
    echo "runtime base venv is missing etf-admission: $RUNTIME_BASE_VENV" >&2
    exit 2
  fi
  VALIDATION_ETF_ADMISSION="$RUNTIME_BASE_VENV/bin/etf-admission"
else
  uv venv "$BUILD_ROOT/venv" >/dev/null
  uv pip install --python "$BUILD_ROOT/venv/bin/python" "$BUILD_ROOT/wheels/core"/etf_strategy_admission-*.whl >/dev/null
  uv pip install --python "$BUILD_ROOT/venv/bin/python" --no-deps "$BUILD_ROOT/wheels/core"/analysis_v2-*.whl >/dev/null
  VALIDATION_ETF_ADMISSION="$BUILD_ROOT/venv/bin/etf-admission"
fi
"$VALIDATION_ETF_ADMISSION" strategy-wheel-verify \
  --wheel-dir "$BUILD_ROOT/wheels/strategies" \
  --lock "$BUILD_ROOT/source/dependency/strategy_wheels.lock.yaml" >/dev/null
rm -rf "$BUILD_ROOT/venv"

if [ -e "$TARGET" ]; then
  echo "release already exists: $TARGET" >&2
  exit 2
fi
if mv -T "$BUILD_ROOT" "$TARGET" 2>/dev/null; then
  :
else
  if [ -e "$TARGET" ]; then
    echo "release already exists: $TARGET" >&2
    exit 2
  fi
  mv "$BUILD_ROOT" "$TARGET"
fi
cleanup_target() {
  rm -rf "$TARGET"
}
trap cleanup_target EXIT
if [ -n "$RUNTIME_BASE_VENV" ]; then
  cp -a "$RUNTIME_BASE_VENV" "$TARGET/venv"
else
  uv venv "$TARGET/venv" >/dev/null
fi
shopt -s nullglob
core_wheels=("$TARGET/wheels/core"/etf_strategy_admission-*.whl)
analysis_wheels=("$TARGET/wheels/core"/analysis_v2-*.whl)
strategy_wheels=("$TARGET/wheels/strategies"/*.whl)
shopt -u nullglob
if [ "${#core_wheels[@]}" -ne 1 ] || [ "${#analysis_wheels[@]}" -ne 1 ] || [ "${#strategy_wheels[@]}" -eq 0 ]; then
  echo "expected 1 core wheel, 1 analysis_v2 wheel, and >=1 strategy wheel in $TARGET/wheels" >&2
  exit 2
fi
uv pip install --python "$TARGET/venv/bin/python" "${core_wheels[0]}" >/dev/null
uv pip install --python "$TARGET/venv/bin/python" --no-deps "${analysis_wheels[0]}" >/dev/null
uv pip install --python "$TARGET/venv/bin/python" --no-deps "${strategy_wheels[@]}" >/dev/null

"$TARGET/venv/bin/python" - "$TARGET" "$RELEASE_ID" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

target = Path(sys.argv[1]).resolve()
release_id = sys.argv[2]
sys.path.insert(0, str(target / "source" / "tools"))
import release_integrity

payload = {
    "schema_version": "etf_runtime_release/2.0",
    "release_id": release_id,
    "release_sha256": release_integrity.release_hash(target),
    "source": "clean-workspace-copy",
    "core_wheel_dir": str(target / "wheels" / "core"),
    "strategy_wheel_dir": str(target / "wheels" / "strategies"),
    "venv": str(target / "venv"),
}
payload.update(release_integrity.config_digests(target))
serialized = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
manifest_path = target / "release_manifest.json"
fd, tmp_name = tempfile.mkstemp(dir=target, prefix=".release_manifest.json.", suffix=".tmp")
tmp_path = Path(tmp_name)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(serialized)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, manifest_path)
except BaseException:
    tmp_path.unlink(missing_ok=True)
    raise
PY
"$TARGET/venv/bin/python" "$TARGET/source/tools/release_integrity.py" verify "$TARGET" >/dev/null
trap - EXIT
printf '%s\n' "$TARGET"
