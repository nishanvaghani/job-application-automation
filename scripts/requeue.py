#!/usr/bin/env python3
"""Carry the dashboard's waiting jobs across a restart (used by restart_dashboard.sh).

    requeue.py capture http://127.0.0.1:8000        # prints the waiting jobs as JSON
    requeue.py requeue http://127.0.0.1:8000 < jobs # queues them again
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def _board_link(item: dict) -> str:
    """The Greenhouse link for a job shown on the company's own site: from that
    site's link alone a new process can't tell which job it is."""
    token, _, job_id = (item.get("key") or "").partition(":")
    if item.get("ats") == "greenhouse" and token and job_id:
        return f"https://job-boards.greenhouse.io/{token}/jobs/{job_id}"
    return item["url"]


def capture(base: str) -> list[dict]:
    """Every queued/applying job that has a URL; [] if no dashboard is running."""
    try:
        try:
            items = _get(base + "/api/queue")["items"]
        except urllib.error.HTTPError:      # a dashboard from before /api/queue (latest 50 only)
            items = _get(base + "/api/status").get("queue") or []
    except (OSError, ValueError, KeyError) as exc:
        print(f"no running dashboard to read a queue from ({exc})", file=sys.stderr)
        return []
    # Only a job still waiting keeps its by-hand flag. One being applied to may be
    # past Submit by the time the old process stops, and must not be sent again.
    return [{"url": _board_link(i), "submit_mode": i.get("submit_mode") or "default",
             "manual": bool(i.get("manual")) and i.get("state") == "queued"}
            for i in items if i.get("state") in ("queued", "applying") and i.get("url")]


def requeue(base: str, items: list[dict]) -> int:
    """Queue them again with the same submit mode. Only jobs you had retried by
    hand keep that privilege; the rest never repeat one that reached the company."""
    groups: dict[tuple, list] = {}
    for i in items:
        groups.setdefault((i["submit_mode"], i["manual"]), []).append(i["url"])
    total = 0
    for (mode, manual), urls in groups.items():
        body = json.dumps({"urls": urls, "submit": mode, "requeue": True, "manual": manual}).encode()
        req = urllib.request.Request(base + "/api/retry", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                n = json.load(r).get("queued", 0)
        except (OSError, ValueError) as exc:
            print(f"  FAILED to re-queue {len(urls)} job(s) ({mode}): {exc}\n  " + "\n  ".join(urls))
            continue
        total += n
        print(f"  re-queued {n} of {len(urls)} ({mode})")
    return total


if __name__ == "__main__":
    action, base_url = sys.argv[1:3]
    if action == "capture":
        print(json.dumps(capture(base_url)))
    else:
        jobs = json.loads(sys.stdin.read() or "[]")
        print(f"total re-queued: {requeue(base_url, jobs)}" if jobs else "nothing in-flight to re-queue")
