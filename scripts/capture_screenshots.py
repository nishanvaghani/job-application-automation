#!/usr/bin/env python3
"""Capture README screenshots of the Control Center.

Run it against the DEMO sandbox (scripts/demo_sandbox.py), never your real
workspace, so no personal data ends up in docs/screenshots/:

    python3 scripts/demo_sandbox.py && (cd demo_sandbox && python3 -m src.main --dashboard 8765 &)
    python3 scripts/capture_screenshots.py http://localhost:8765
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parent.parent / "docs" / "screenshots"
# The demo has no Gmail account, so the inbox "Reality check" panel would only
# say "Gmail not connected". Feed it a sample result (screenshots only).
SAMPLE_REALITY = {
    "state": "done", "msg": "", "available": True, "claimed": 455, "confirmed": 412,
    "unconfirmed": 43, "rate": 91, "scanned_messages": 3184,
    "unconfirmed_items": [{"company": c, "ts_epoch": time.time() - i * 5400}
                          for i, c in enumerate(["Atlas Freight", "Beacon Legal",
                                                 "Cascade Ops", "Ember Social"])],
}
VIEWS = ["dashboard", "find", "apps", "analytics", "blockers", "answers"]


def main(base: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900},
                                device_scale_factor=2, color_scheme="dark")
        page.route("**/api/reality*", lambda r: r.fulfill(
            content_type="application/json", body=json.dumps(SAMPLE_REALITY)))
        page.goto(base, wait_until="networkidle")
        page.wait_for_timeout(2500)
        for view in VIEWS:
            page.evaluate(f"showView('{view}')")
            if view == "find":  # recent postings only: "7d" window
                page.click("button.win[data-h='168']")
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(2000)  # let charts/tables render
            page.screenshot(path=str(OUT / f"{view}.png"))
            print("saved", OUT / f"{view}.png")
        browser.close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8765")
