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
def sample_reality(claimed: int) -> dict:
    confirmed = round(claimed * 0.91)
    return {
        "state": "done", "msg": "", "available": True, "claimed": claimed, "confirmed": confirmed,
        "unconfirmed": claimed - confirmed, "scanned_messages": 3184,
        "rate": round(100 * confirmed / claimed) if claimed else 0,
        "unconfirmed_items": [{"company": c, "ts_epoch": time.time() - i * 5400}
                              for i, c in enumerate(["Atlas Freight", "Beacon Legal",
                                                     "Cascade Ops", "Ember Social"])],
    }


# dashboard page -> image name in docs/screenshots/
VIEWS = {"dashboard": "dashboard", "find": "find", "apps": "apps", "analytics": "analytics",
         "needs": "needs-you", "answers": "answers"}


def main(base: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900},
                                device_scale_factor=2, color_scheme="dark")
        reality = sample_reality(0)
        page.route("**/api/reality*", lambda r: r.fulfill(
            content_type="application/json", body=json.dumps(reality)))
        page.goto(base, wait_until="networkidle")
        page.wait_for_timeout(2500)
        # the same total as the demo's own "Submitted" tile
        reality.update(sample_reality(page.evaluate("lastSummary.reached_ats")))
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(2500)
        for view, name in VIEWS.items():
            page.evaluate(f"showView('{view}')")
            if view == "find":  # recent postings only: "7d" window
                page.click("button.win[data-h='168']")
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(2000)  # let charts/tables render
            page.screenshot(path=str(OUT / f"{name}.png"))
            print("saved", OUT / f"{name}.png")
        browser.close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8765")
