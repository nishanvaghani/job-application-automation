"""Another website must not be able to show the dashboard inside its own page."""
import urllib.error
import urllib.request

import pytest
from playwright.sync_api import sync_playwright


@pytest.mark.parametrize("path", ["/", "/api/status", "/api/ext/resume", "/nope"])
def test_every_reply_forbids_framing(dash, path):
    req = urllib.request.Request(f"http://127.0.0.1:{dash.port}{path}", headers={"X-Ext-Token": "test-token"})
    try:
        h = urllib.request.urlopen(req, timeout=10).headers
    except urllib.error.HTTPError as e:
        h = e.headers
    assert h["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in h["Content-Security-Policy"]


@pytest.mark.parametrize("tag", ["iframe", "embed", "object"])
def test_other_site_cannot_embed_it_but_you_can_open_it(dash, site, tag):
    url, attr = f"http://127.0.0.1:{dash.port}/", "data" if tag == "object" else "src"
    site.pages["/"] = f'<{tag} {attr}="{url}" width=900 height=600></{tag}><a href="{url}">open</a>'
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.goto(site.url.replace("127.0.0.1", "localhost") + "/")
        pg.wait_for_timeout(700)
        assert not [f for f in pg.frames[1:] if f.evaluate("typeof exportCSV") == "function"]
        pg.click("a")
        pg.wait_for_url(url)
        assert pg.evaluate("typeof exportCSV") == "function"
        b.close()
