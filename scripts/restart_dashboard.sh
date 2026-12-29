#!/usr/bin/env bash
# Restarts the dashboard and automatically re-queues whatever was
# queued/applying at the moment of restart. Killing the process drops any
# in-flight/not-yet-started job with no other record of it (the DB write only
# happens once an application finishes) — this captures each one's URL +
# submit mode (scripts/requeue.py) right before the kill, then resubmits them via
# /api/retry once the fresh process is up, so nothing needs to be manually
# re-run after a restart.
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${1:-8000}"
BASE="http://127.0.0.1:$PORT"

INFLIGHT_JSON=$(.venv/bin/python scripts/requeue.py capture "$BASE")

# If the login service is loaded, launchd owns the process (and would respawn it
# after a pkill, leaving two dashboards), so restart through launchd instead.
SERVICE="gui/$(id -u)/com.nishan.autojob-dashboard"
if launchctl print "$SERVICE" > /dev/null 2>&1; then
    launchctl kickstart -k "$SERVICE"
else
    pkill -f "src.main --dashboard" 2>/dev/null || true
    sleep 2
    nohup .venv/bin/python -m src.main --dashboard > /tmp/dashboard.log 2>&1 &
    disown
fi
sleep 3

for i in 1 2 3 4 5; do
    curl -s "$BASE/api/status" > /dev/null && break
    sleep 1
done

echo "$INFLIGHT_JSON" | .venv/bin/python scripts/requeue.py requeue "$BASE"

echo "up: $(curl -s "$BASE/api/status" | .venv/bin/python -c 'import json,sys; print(json.load(sys.stdin).get("queue_total"))')"
