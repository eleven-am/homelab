#!/bin/bash
set -u

ALERT_CONFIG=/etc/builder-alert.env
ALERT_KEY_FILE=/etc/builder-alert.key
ALERT_API=https://usesend.maix.ovh/api/v1/emails
REMINDER_SECONDS=3600

. "$ALERT_CONFIG"
. "$ALERT_KEY_FILE"

send_email() {
  local subject="$1" body="$2" payload
  payload=$(jq -n --arg from "$ALERT_FROM" --arg to "$ALERT_TO" --arg subject "$subject" --arg text "$body" \
    '{from: $from, to: $to, subject: $subject, text: $text}')
  if ! curl -fsS -m 20 "$ALERT_API" \
      -H "Authorization: Bearer $USESEND_KEY" \
      -H "Content-Type: application/json" \
      -d "$payload" >/dev/null; then
    echo "alert email failed: $subject" >&2
    return 1
  fi
  echo "alert email sent: $subject"
}

report_alerts() {
  local state_dir="$1" label="$2" now key file
  local -n active_alerts="$3"
  now=$(date +%s)

  for key in "${!active_alerts[@]}"; do
    file="$state_dir/alert.$key"
    if [ ! -f "$file" ]; then
      send_email "[$label] $key: ${active_alerts[$key]}" "${active_alerts[$key]}" && echo "$now" > "$file"
    elif [ $((now - $(cat "$file"))) -ge "$REMINDER_SECONDS" ]; then
      send_email "[$label] still $key: ${active_alerts[$key]}" "Still happening: ${active_alerts[$key]}" && echo "$now" > "$file"
    fi
  done

  for file in "$state_dir"/alert.*; do
    [ -e "$file" ] || continue
    key=${file##*/alert.}
    if [ -z "${active_alerts[$key]+set}" ]; then
      send_email "[$label] resolved $key" "$key is back to normal." && rm -f "$file"
    fi
  done
}
