#!/usr/bin/env bash
# Restarts the dashboard and automatically re-queues whatever was
# queued/applying at the moment of restart. Killing the process drops any
# in-flight/not-yet-started job with no other record of it (the DB write only
# happens once an application finishes) — this captures each one's URL +
# submit mode from /api/status right before the kill, then resubmits them via
# /api/retry once the fresh process is up, so nothing needs to be manually
# re-run after a restart.
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${1:-8000}"
BASE="http://127.0.0.1:$PORT"

INFLIGHT_JSON=$(curl -s "$BASE/api/status" || echo '{}')

pkill -f "src.main --dashboard" 2>/dev/null || true
sleep 2
nohup .venv/bin/python -m src.main --dashboard > /tmp/dashboard.log 2>&1 &
disown
sleep 3

for i in 1 2 3 4 5; do
    curl -s "$BASE/api/status" > /dev/null && break
    sleep 1
done

echo "$INFLIGHT_JSON" | BASE="$BASE" .venv/bin/python -c "
import json, os, sys, urllib.request

base = os.environ['BASE']
try:
    data = json.load(sys.stdin)
except Exception:
    data = {}
items = data.get('queue') or []
by_mode = {}
for it in items:
    if it.get('state') not in ('queued', 'applying'):
        continue
    url = it.get('url')
    if not url:
        continue
    mode = it.get('submit_mode') or 'default'
    by_mode.setdefault(mode, []).append(url)

if not by_mode:
    print('nothing in-flight to re-queue')
else:
    total = 0
    for mode, urls in by_mode.items():
        body = json.dumps({'urls': urls, 'submit': mode}).encode()
        req = urllib.request.Request(base + '/api/retry', data=body,
                                      headers={'Content-Type': 'application/json'})
        try:
            resp = json.loads(urllib.request.urlopen(req).read())
        except Exception as exc:
            print(f'  failed to re-queue {len(urls)} ({mode}): {exc}')
            continue
        n = resp.get('queued', 0)
        total += n
        print(f'  re-queued {n} ({mode})')
    print(f'total re-queued: {total}')
"

echo "up: $(curl -s "$BASE/api/status" | .venv/bin/python -c 'import json,sys; print(json.load(sys.stdin).get("queue_total"))')"
