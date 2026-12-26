#!/bin/bash
set -euo pipefail

if [ -z "${ETF_ADMISSION_RELEASE_ID:-}" ]; then
  echo "ETF_ADMISSION_RELEASE_ID is required" >&2
  exit 2
fi
RELEASE_ID="$ETF_ADMISSION_RELEASE_ID"
if [[ ! "$RELEASE_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || [[ "$RELEASE_ID" == *..* ]]; then
  echo "invalid ETF_ADMISSION_RELEASE_ID (allowed [A-Za-z0-9._-], no '..'): $RELEASE_ID" >&2
  exit 2
fi
ADMISSION_HOME="${ETF_ADMISSION_HOME:-$HOME/.etf-strategy-admission}"
RELEASE_ROOT="${ETF_ADMISSION_RELEASE_ROOT:-${ADMISSION_HOME}/releases}"
case "$ADMISSION_HOME$RELEASE_ROOT" in
  *[[:space:]]*)
    echo "ADMISSION_HOME and RELEASE_ROOT must not contain whitespace for crontab installation" >&2
    exit 2
    ;;
esac
WRAPPER="${RELEASE_ROOT}/${RELEASE_ID}/source/tools/run_personal_forward_cron.sh"
if [ ! -x "$WRAPPER" ]; then
  echo "personal release cron wrapper is missing or not executable: $WRAPPER" >&2
  exit 2
fi
LINE="30 20 * * 1-5 ETF_ADMISSION_ENV=${ADMISSION_HOME}/cron.env ETF_ADMISSION_CRON_LOG=${ADMISSION_HOME}/personal-state-v4/logs/cron.log /bin/bash ${WRAPPER} >> ${ADMISSION_HOME}/personal-state-v4/logs/cron.log 2>&1"
CURRENT="$(mktemp)"
UPDATED="$(mktemp)"
CRON_ERR="$(mktemp)"
trap 'rm -f "$CURRENT" "$UPDATED" "$CRON_ERR"' EXIT

CRONTAB_CMD="${ETF_ADMISSION_CRONTAB_BIN:-/usr/bin/crontab}"
set +e
"$CRONTAB_CMD" -l > "$CURRENT" 2> "$CRON_ERR"
cron_rc=$?
set -e
if [ "$cron_rc" -ne 0 ]; then
  if grep -qiE 'no crontab for' "$CRON_ERR"; then
    : > "$CURRENT"
  else
    echo "failed to read existing crontab (rc=$cron_rc); refusing to overwrite:" >&2
    cat "$CRON_ERR" >&2
    exit 2
  fi
fi

grep -v "ETF_ADMISSION_ENV=${ADMISSION_HOME}/cron.env.*run_\(daily\|daily_paper\|personal_forward\)_cron.sh" "$CURRENT" > "$UPDATED" || true
printf '%s\n' "$LINE" >> "$UPDATED"
if [ -n "${ETF_ADMISSION_CRONTAB_BIN:-}" ]; then
  if ! perl -e 'alarm 30; exec @ARGV' "$ETF_ADMISSION_CRONTAB_BIN" - < "$UPDATED"; then
    echo "crontab installation failed or timed out; run this installer from an interactive user session" >&2
    exit 2
  fi
else
  if ! perl -e 'alarm 30; exec @ARGV' /usr/bin/crontab - < "$UPDATED"; then
    echo "crontab installation failed or timed out; run this installer from an interactive user session" >&2
    exit 2
  fi
fi
count="$("$CRONTAB_CMD" -l | grep -c "ETF_ADMISSION_ENV=${ADMISSION_HOME}/cron.env.*run_personal_forward_cron.sh" || true)"
if [ "$count" -ne 1 ]; then
  echo "expected exactly one personal ETF cron line, found $count" >&2
  exit 2
fi
printf 'installed: %s\n' "$LINE"
