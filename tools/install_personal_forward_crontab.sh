#!/bin/bash
set -euo pipefail

if [ -z "${ETF_ADMISSION_RELEASE_ID:-}" ]; then
  echo "ETF_ADMISSION_RELEASE_ID is required" >&2
  exit 2
fi
RELEASE_ID="$ETF_ADMISSION_RELEASE_ID"
WRAPPER="/Users/yuping/.etf-strategy-admission/releases/${RELEASE_ID}/source/tools/run_personal_forward_cron.sh"
if [ ! -x "$WRAPPER" ]; then
  echo "personal release cron wrapper is missing or not executable: $WRAPPER" >&2
  exit 2
fi
LINE="30 20 * * 1-5 ETF_ADMISSION_ENV=/Users/yuping/.etf-strategy-admission/cron.env ETF_ADMISSION_CRON_LOG=/Users/yuping/.etf-strategy-admission/personal-state-v4/logs/cron.log /bin/bash ${WRAPPER} >> /Users/yuping/.etf-strategy-admission/personal-state-v4/logs/cron.log 2>&1"
CURRENT="$(mktemp)"
UPDATED="$(mktemp)"
trap 'rm -f "$CURRENT" "$UPDATED"' EXIT
/usr/bin/crontab -l 2>/dev/null > "$CURRENT" || true
/usr/bin/grep -v 'ETF_ADMISSION_ENV=/Users/yuping/.etf-strategy-admission/cron.env.*run_\(daily\|daily_paper\|personal_forward\)_cron.sh' "$CURRENT" > "$UPDATED" || true
printf '%s\n' "$LINE" >> "$UPDATED"
if ! perl -e 'alarm 30; exec @ARGV' /usr/bin/crontab - < "$UPDATED"; then
  echo "crontab installation failed or timed out; run this installer from an interactive user session" >&2
  exit 2
fi
count="$(/usr/bin/crontab -l | /usr/bin/grep -c 'ETF_ADMISSION_ENV=/Users/yuping/.etf-strategy-admission/cron.env.*run_personal_forward_cron.sh' || true)"
if [ "$count" -ne 1 ]; then
  echo "expected exactly one personal ETF cron line, found $count" >&2
  exit 2
fi
printf 'installed: %s\n' "$LINE"
