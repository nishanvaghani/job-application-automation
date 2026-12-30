"""Odd requests, other websites, stalled clients, CSV export, and a damaged Excel log."""
import http.client
import socket
import threading
import time
from pathlib import Path

import openpyxl
import pytest

from src.discover import Job
from src.tracker import Tracker

JSON = {"Content-Type": "application/json"}


def ask(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        c.request(method, path, body, headers or {})
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


@pytest.mark.parametrize("path,code", [
    ("/api/shot?f=" + "a" * 5000 + ".png", 404), ("/api/shot-note?f=" + "a" * 5000, 200)])
def test_very_long_file_names_get_an_answer(dash, path, code):
    assert ask(dash.port, "GET", path)[0] == code


def test_deeply_nested_body_is_refused(dash):
    assert ask(dash.port, "POST", "/api/retry", "[" * 100000, JSON)[0] == 400


def test_broken_characters_are_replaced_not_fatal(dash):
    dash.engine.pending_q.add("Favourite editor?")
    card = dash.call("/api/needs-you")[1]["questions"][0]["id"]
    s, _ = ask(dash.port, "POST", "/api/needs-you",
               '{"action":"answer","id":"' + card + '","answer":"vim \\ud800 \\ud83d\\ude00"}', JSON)
    assert s == 200
    assert dash.engine.learned.all()[0]["answer"] == "vim ? \U0001f600"      # a real emoji survives
    s, _ = ask(dash.port, "POST", "/api/records",
               '{"kind":"interview","action":"add","fields":{"company":"A\\udfff"}}', JSON)
    assert s == 200 and dash.engine.interviews.list()[0]["company"] == "A?"
    s, _ = ask(dash.port, "POST", "/api/ext/answer_batch", '{"fields":[{"question":"Q\\ud800"}]}',
               {**JSON, "X-Ext-Token": "test-token"})
    assert s == 200


def test_a_failed_save_is_reported(dash, monkeypatch):
    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(dash.engine.learned, "save", full)
    dash.engine.pending_q.add("Q?")
    card = dash.call("/api/needs-you")[1]["questions"][0]["id"]
    s, body = ask(dash.port, "POST", "/api/needs-you", '{"action":"answer","id":"' + card + '","answer":"a"}', JSON)
    assert s == 500 and b"No space left" in body


@pytest.mark.parametrize("headers", [{"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
                                     {"Origin": "https://evil.example"}])
def test_other_websites_cannot_start_a_rescan(dash, headers):
    dash.engine._refresh_now.clear()
    assert ask(dash.port, "GET", "/api/discover?refresh=1", None, headers)[0] == 403
    assert not dash.engine._refresh_now.is_set()
    assert ask(dash.port, "GET", "/api/discover?refresh=1", None, {"Sec-Fetch-Site": "same-origin"})[0] == 200
    assert dash.engine._refresh_now.is_set()


def test_a_link_to_the_dashboard_and_the_extension_still_work(dash):
    assert ask(dash.port, "GET", "/", None, {"Sec-Fetch-Site": "cross-site"})[0] == 200
    s, body = ask(dash.port, "GET", "/api/ext/ping", None, {
        "Sec-Fetch-Site": "cross-site", "Origin": "chrome-extension://abc", "X-Ext-Token": "test-token"})
    assert s == 200 and b"true" in body


@pytest.fixture
def short_timeout(monkeypatch):
    from src import dashboard
    monkeypatch.setattr(dashboard, "REQUEST_TIMEOUT", 0.5, raising=False)


def test_stalled_clients_are_let_go(short_timeout, dash):
    before = threading.active_count()
    socks = []
    for _ in range(30):
        s = socket.create_connection(("127.0.0.1", dash.port))
        s.sendall(f"POST /api/retry HTTP/1.1\r\nHost: 127.0.0.1:{dash.port}\r\n"
                  "Content-Type: application/json\r\nContent-Length: 50\r\n\r\n{".encode())
        socks.append(s)
    assert ask(dash.port, "GET", "/api/queue")[0] == 200
    end = time.time() + 4
    while threading.active_count() > before + 2 and time.time() < end:
        time.sleep(0.05)
    left = threading.active_count() - before
    for s in socks:
        s.close()
    assert left <= 2


def test_csv_export_has_no_formulas(dash, cfg):
    from playwright.sync_api import sync_playwright
    t = Tracker(cfg.root / "applied.sqlite3")
    for i, title in enumerate(['=HYPERLINK("http://evil","x")', "+1", "-1", "@SUM(1)", "\t=1", "C++ Dev"]):
        t.record(Job(company="acme", job_id=str(i), title=title, location="", company_name="=1+1",
                     url=f"https://job-boards.greenhouse.io/acme/jobs/{i}"), "submitted", "=2")
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.goto(f"http://127.0.0.1:{dash.port}/")
        pg.wait_for_selector("tr.approw", state="attached")
        with pg.expect_download() as d:
            pg.evaluate("exportCSV()")
        import csv
        got = list(csv.reader(Path(d.value.path()).read_text(encoding="utf-8").splitlines()))[1:]
        b.close()
    assert len(got) == 6
    assert not [c for r in got for c in r if c.lstrip()[:1] in tuple("=+-@")]
    assert "C++ Dev" in {r[2] for r in got} and '\'=HYPERLINK("http://evil","x")' in {r[2] for r in got}


def test_a_damaged_excel_log_does_not_hide_a_submission(cfg, llm, engine_cls, monkeypatch):
    import src.apply
    (cfg.root / "applications.xlsx").write_bytes(b"PK half")

    class Sent:
        def apply(self, job):
            return "submitted", "thanks"
    monkeypatch.setattr(src.apply, "applier_for", lambda *a, **k: Sent())
    e = engine_cls(cfg, llm)
    jobs = [Job(company="acme", job_id=str(i), title=f"Dev {i}", location="", company_name="Acme",
                url=f"https://job-boards.greenhouse.io/acme/jobs/{i}") for i in (1, 2)]
    for j in jobs:
        e._cache_by_key[j.key] = j
    e.enqueue([j.key for j in jobs], "submit")
    e.q.join()
    assert [e.status[j.key]["state"] for j in jobs] == ["submitted", "submitted"]
    assert openpyxl.load_workbook(cfg.root / "applications.xlsx").active.max_row == 3
