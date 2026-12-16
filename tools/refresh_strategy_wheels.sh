#!/bin/bash
set -euo pipefail

# Rebuild all strategy wheels under strategies/*/pyproject.toml into an immutable
# output directory and refresh strategy_wheels.lock.yaml + strategy_registry.lock.yaml.

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_DIR="${1:-$REPO_ROOT/var/evidence/strategy_wheels_release_$(TZ=Asia/Shanghai date +%Y%m%d)}"
CLI="${ETF_ADMISSION_CLI:-etf-admission}"

if [ -e "$OUT_DIR" ] && [ -n "$(ls -A "$OUT_DIR" 2>/dev/null || true)" ]; then
  echo "output wheel directory already exists and is non-empty: $OUT_DIR" >&2
  exit 2
fi
mkdir -p "$(dirname "$OUT_DIR")"
STAGING="${OUT_DIR}.staging.$$"
trap 'rm -rf "$STAGING"' EXIT
mkdir -p "$STAGING"

built=0
for pkg in "$REPO_ROOT"/strategies/*/pyproject.toml; do
  [ -f "$pkg" ] || continue
  strat_dir="$(dirname "$pkg")"
  uv build --wheel --out-dir "$STAGING" "$strat_dir" >/dev/null
  built=$((built + 1))
done

if [ "$built" -eq 0 ]; then
  echo "no strategy packages found under $REPO_ROOT/strategies" >&2
  exit 2
fi

rmdir "$OUT_DIR" 2>/dev/null || true
mv "$STAGING" "$OUT_DIR"
trap - EXIT

"$CLI" strategy-wheel-lock \
  --wheel-dir "$OUT_DIR" \
  --output "$REPO_ROOT/dependency/strategy_wheels.lock.yaml"
"$CLI" strategy-wheel-verify \
  --wheel-dir "$OUT_DIR" \
  --lock "$REPO_ROOT/dependency/strategy_wheels.lock.yaml"
"$CLI" registry-lock \
  --project-root "$REPO_ROOT" \
  --output "$REPO_ROOT/dependency/strategy_registry.lock.yaml"
"$CLI" registry-verify \
  --project-root "$REPO_ROOT" \
  --lock "$REPO_ROOT/dependency/strategy_registry.lock.yaml"

printf 'refreshed %s strategy wheels into %s\n' "$built" "$OUT_DIR"
