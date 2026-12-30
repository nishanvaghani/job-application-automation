"""Chrome starts its own updater, which outlives it and inherits its output. Playwright
waits for that output to end, so a finished job hung for ~10 minutes."""
import os
import stat
import time

import pytest
from playwright.sync_api import sync_playwright

from src import browser


@pytest.fixture
def fake_chrome(tmp_path, monkeypatch):
    with sync_playwright() as pw:
        real = pw.chromium.executable_path
    exe = tmp_path / "chrome with space"
    exe.write_text(f'#!/bin/sh\nsleep 25 &\nexec "{real}" "$@"\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(browser, "CHROME_PATHS", {"chrome": [str(exe)]})
    return exe


def test_closing_does_not_wait_for_chromes_updater(fake_chrome):
    with sync_playwright() as pw:
        b = browser.launch(pw, "chrome", headless=True)
        page = b.new_page()
        page.set_content("<p>hello</p>")
        assert page.inner_text("p") == "hello"
        start = time.time()
        b.close()
    assert time.time() - start < 10


def test_an_apply_run_uses_it(fake_chrome, cfg, llm):
    from src.apply import GreenhouseApplier
    cfg.settings["browser_channel"] = "chrome"
    with sync_playwright() as pw:
        b = GreenhouseApplier(cfg, llm)._launch_browser(pw)
        b.new_page()
        start = time.time()
        b.close()
    assert time.time() - start < 10


def test_no_chrome_falls_back_to_the_bundled_browser(monkeypatch, capsys):
    monkeypatch.setattr(browser, "CHROME_PATHS", {"nope": []})
    with sync_playwright() as pw:
        b = browser.launch(pw, "nope", headless=True)
        assert b.new_page().evaluate("1+1") == 2
        b.close()


def test_the_helper_script_can_run():
    assert os.access(browser.QUIET, os.X_OK)
