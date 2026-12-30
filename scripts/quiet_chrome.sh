#!/bin/sh
# Starts Chrome with its output going nowhere (used by src/browser.py). Chrome starts
# its own updater, which outlives it and inherits its output; Playwright waits for
# that output to end before it calls Chrome closed.
exec "$AUTOJOB_CHROME" "$@" >/dev/null 2>&1
