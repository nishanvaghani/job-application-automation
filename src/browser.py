"""Start the browser the bot drives: the user's real Chrome, else bundled Chromium."""
from __future__ import annotations

import os
from pathlib import Path

QUIET = Path(__file__).resolve().parent.parent / "scripts" / "quiet_chrome.sh"

# Where Chrome lives, per channel, on the systems where its updater keeps
# Playwright waiting (macOS). Anywhere else Playwright finds it by itself.
CHROME_PATHS = {
    "chrome": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome")],
}


def launch(pw, channel: str, headless: bool):
    """Prefer the user's real Google Chrome; fall back to bundled Chromium."""
    if channel:
        path = next((p for p in CHROME_PATHS.get(channel, []) if os.path.exists(p)), None)
        if path and os.access(QUIET, os.X_OK):
            try:
                return pw.chromium.launch(channel=channel, headless=headless, executable_path=str(QUIET),
                                          env={**os.environ, "AUTOJOB_CHROME": path})
            except Exception as exc:  # noqa: BLE001
                print(f"  ! Chrome didn't start the usual way ({str(exc).splitlines()[0]}); trying again")
        try:
            return pw.chromium.launch(channel=channel, headless=headless)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! Chrome ('{channel}') unavailable ({exc}); using bundled Chromium")
    return pw.chromium.launch(headless=headless)
