"""The dashboard page with hostile or awkward text, and the API with bad input."""
import socket
import time
from datetime import datetime, timezone

import pytest

from src.discover import Job


def job(jid="1", title="Engineer"):
    url = f"https://job-boards.greenhouse.io/acme/jobs/{jid}"
    return Job(company="acme", job_id=jid, title=title, location="", url=url, company_name="acme",
               posted_at=datetime.now(timezone.utc), apply_url=url)


EVIL = "x');window.PWN=1;('"
HTML = '<img src=x onerror="window.PWN=1">"\'><script>window.PWN=1</script>'


@pytest.fixture
def ui(dash):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.set_default_timeout(5000)
        page.on("dialog", lambda d: d.accept())
        page.goto(f"http://127.0.0.1:{dash.port}/")
        yield page
        b.close()


def review(dash, page, company):
    dash.engine.review_q.add(company=company, role="r", url=job().url, ats="x", shot="",
                             guesses=[{"question": "q one", "note": "n"}])
    page.evaluate("showView('review');loadReview()")
    page.wait_for_selector(".review-app", state="attached")


@pytest.mark.parametrize("company", ["Levi's", EVIL, 'A "B" & <C>', "back\\slash"])
@pytest.mark.parametrize("button", ["Retry", "Dismiss"])
def test_review_buttons_work_for_any_company_name(dash, ui, company, button):
    review(dash, ui, company)
    ui.evaluate("t=>[...document.querySelectorAll('.review-app button')]"
                ".find(b=>b.innerText.includes(t)||b.textContent.includes(t)).click()", button)
    for _ in range(50):
        if not dash.engine.review_q.list():
            break
        ui.wait_for_timeout(40)
    assert dash.engine.review_q.list() == [] and ui.evaluate("window.PWN") is None


def test_hostile_text_never_runs(dash, ui):
    e = dash.engine
    e._tracker.record(job(title=HTML), "dry_run", HTML)
    e._cache_jobs, e._warming = [job("7", title=HTML)], False
    e.pending_q.add(HTML, [HTML, EVIL], HTML, HTML)
    e.learned.save("q " + HTML, HTML)
    e.review_q.add(company=EVIL, role=HTML, url="u", ats=HTML, shot=HTML,
                   guesses=[{"question": HTML, "note": HTML, "learnable": True, "options": [HTML, EVIL]}])
    e.interviews.add(dict.fromkeys(("company", "title", "stage", "date", "outcome", "notes"), HTML))
    e.visa.add(dict.fromkeys(("label", "date", "status", "notes"), HTML))
    e.skip_review.add(HTML)
    e.pending = {"question": HTML, "options": [HTML], "company": HTML, "role": HTML, "ts": time.time()}
    ui.reload()
    for v in ("dashboard", "find", "review", "blockers", "interviews", "visa", "answers", "history"):
        ui.evaluate("v=>{try{showView(v)}catch(e){}}", v)
        ui.wait_for_timeout(100)
    ui.evaluate("poll()")
    ui.wait_for_timeout(300)
    ui.evaluate("document.querySelectorAll('tr.approw').forEach(r=>openDrawer(r))")
    ui.wait_for_timeout(200)
    assert ui.evaluate("window.PWN") is None


@pytest.mark.parametrize("bad", ["javascript:window.PWN=1", " JavaScript:window.PWN=1", "data:text/html,x"])
def test_only_web_links_are_clickable(dash, ui, bad):
    e = dash.engine
    good = job("9", title="Good")
    j = job("8")
    j.url = bad
    e._cache_jobs, e._warming = [j, good], False
    e._tracker.record(j, "dry_run")
    e._tracker.record(good, "dry_run")
    ui.reload()
    ui.evaluate("selectWin('All');poll()")
    ui.wait_for_function("document.querySelectorAll('#foundb a').length&&document.querySelectorAll('#histb a').length")
    ui.evaluate("document.querySelectorAll('tr.approw').forEach(r=>openDrawer(r))")
    hrefs = ui.evaluate("[...document.querySelectorAll('a[href]')].map(a=>a.href)")
    assert good.url in hrefs
    assert not [h for h in hrefs if h.lower().startswith(("javascript:", "data:"))]


# --- API -----------------------------------------------------------------------
@pytest.mark.parametrize("raw", [b"[]", b'["x"]', b'"s"', b"5", b"null", b"{broken", b"\xff\xfe"])
@pytest.mark.parametrize("path", ["/api/apply", "/api/retry", "/api/review", "/api/learned", "/api/blockers"])
def test_a_body_that_is_not_an_object_gets_400(dash, path, raw):
    assert dash.call(path, raw=raw)[0] == 400


@pytest.mark.parametrize("path,body", [
    ("/api/learned", {"match": 5, "action": "edit"}), ("/api/apply", {"keys": [{}]}), ("/api/apply", {"keys": 5}),
    ("/api/retry", {"urls": 5}), ("/api/retry", {"urls": "https://x"}),
    ("/api/records", {"kind": "visa", "action": "add", "fields": "x"}), ("/api/records", {"kind": []}),
    ("/api/review", {"action": "resolve_question", "question": 5, "answer": "x"}),
    ("/api/documents", {"kind": "resume", "filename": [], "fields": {}}),
    ("/api/documents", {"kind": "resume", "filename": "a", "fields": "x"})])
def test_wrong_types_get_400_and_change_nothing(dash, cfg, path, body):
    assert dash.call(path, body)[0] == 400
    assert dash.engine.status == {} and dash.engine.visa.list() == []
    assert not (cfg.root / "config" / "resume_notes.json").exists()


def test_a_normal_request_still_works_after_bad_ones(dash):
    dash.call("/api/retry", raw=b"[]")
    assert dash.call("/api/retry", {"urls": [job().url], "submit": "dry"})[1]["queued"] == 1


def test_an_enormous_body_is_refused_at_once(dash):
    with socket.create_connection(("127.0.0.1", dash.port), timeout=5) as s:
        s.sendall(b"POST /api/retry HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
                  b"Content-Length: 99999999999\r\n\r\n{" % dash.port)
        assert b" 413 " in s.recv(100)
