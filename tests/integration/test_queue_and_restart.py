"""Findings 18, 19, 20 and 21: retries, cooldown, restart re-queue, honest saves."""
import json
import threading
from datetime import datetime, timezone

import pytest

from scripts import requeue
from src.discover import Job
from src.tracker import Tracker

GH = "https://job-boards.greenhouse.io/{}/jobs/{}"


def job(jid="1", company="acme", title="Software Engineer"):
    return Job(company=company, job_id=jid, title=title, location="", url=GH.format(company, jid),
               company_name=company, posted_at=datetime.now(timezone.utc), apply_url=GH.format(company, jid))


@pytest.fixture
def engine(cfg, llm, engine_cls, monkeypatch):
    """Real workers; the browser step is replaced and only counted."""
    applied = []

    class FakeApplier:
        def apply(self, j):
            applied.append(j.key)
            return "submitted", "ok"
    monkeypatch.setattr("src.apply.applier_for", lambda *a, **k: FakeApplier())
    e = engine_cls(cfg, llm)
    e.applied = applied
    return e


def drain(e):
    t = threading.Thread(target=e.q.join, daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive()


@pytest.mark.parametrize("status", ["submitted_unconfirmed", "verify_timeout", "verify_needed",
                                    "error", "dry_run", "captcha_blocked", "skipped_cooldown"])
def test_the_retry_button_really_retries(engine, status):
    engine._tracker.record(job(), status)
    assert engine.enqueue_urls([job().url], "submit", manual=True) == 1
    drain(engine)
    assert engine.applied == ["acme:1"]


def test_a_confirmed_submission_is_never_repeated_even_by_hand(engine):
    engine._tracker.record(job(), "submitted")
    engine.enqueue_urls([job().url], "submit", manual=True)
    drain(engine)
    assert engine.applied == []


def test_manual_retry_still_respects_the_same_role_submitted_elsewhere(engine):
    engine._tracker.record(job("2"), "submitted")
    engine._tracker.record(job("1"), "submitted_unconfirmed")
    engine.enqueue_urls([job("1").url], "submit", manual=True)
    drain(engine)
    assert engine.applied == []


@pytest.mark.parametrize("status", ["submitted_unconfirmed", "verify_timeout", "verify_needed"])
def test_an_automatic_requeue_never_repeats_a_job_that_reached_the_company(engine, status):
    engine._tracker.record(job(), status)
    engine.enqueue_urls([job().url], "submit")
    drain(engine)
    assert engine.applied == []


def test_a_manual_flag_does_not_stick_to_the_next_automatic_queueing(engine):
    engine._tracker.record(job(), "error")
    engine.enqueue_urls([job().url], "submit", manual=True)
    drain(engine)
    engine._tracker.record(job(), "submitted_unconfirmed")
    engine.enqueue_urls([job().url], "submit")
    drain(engine)
    assert engine.applied == ["acme:1"]


def test_untitled_jobs_at_one_company_are_not_the_same_role(engine):
    engine.enqueue_urls([GH.format("acme", 1), GH.format("acme", 2)], "submit", manual=True)
    drain(engine)
    assert sorted(engine.applied) == ["acme:1", "acme:2"]


def test_cooldown_ends(tmp_path):
    t = Tracker(tmp_path / "a.sqlite3")
    t.record(job("1"), "submitted")
    t.record(job("2"), "skipped_cooldown")
    assert not t.already_handled("acme:2")
    assert t.role_done("acme", "Software Engineer", within_days=15)
    t.conn.execute("UPDATE applications SET ts=datetime('now','-20 days')")
    assert not t.role_done("acme", "Software Engineer", within_days=15)
    t.close()


def test_a_job_whose_cooldown_ended_is_listed_again(dash):
    e = dash.engine
    e._cache_jobs, e._warming = [job("2")], False
    e._tracker.record(job("1"), "submitted")
    e._tracker.record(job("2"), "skipped_cooldown")
    assert e.list_jobs(1e9)["count"] == 0
    e._tracker.conn.execute("UPDATE applications SET ts=datetime('now','-20 days')")
    e._tracker.conn.commit()
    assert e.list_jobs(1e9)["count"] == 1


# --- restart -----------------------------------------------------------------
def test_restart_keeps_the_whole_queue_with_modes_and_manual_flags(dash):
    base = f"http://127.0.0.1:{dash.port}"
    urls = [GH.format(f"co{i}", i) for i in range(120)]
    dash.call("/api/retry", {"urls": urls[:60], "submit": "dry", "requeue": True})
    dash.call("/api/retry", {"urls": urls[60:], "submit": "submit"})
    dash.engine._set("done:1", "submitted", "", job("9", "done"))
    items = requeue.capture(base)
    assert len(items) == 120
    before = {k: (v["submit_mode"], v["manual"]) for k, v in dash.engine.status.items() if k != "done:1"}
    dash.engine.status.clear()
    dash.engine._manual.clear()
    assert requeue.requeue(base, items) == 120
    assert {k: (v["submit_mode"], v["manual"]) for k, v in dash.engine.status.items()} == before


def test_restart_from_a_server_without_the_new_route(site):
    site.pages["/api/status"] = json.dumps({"queue": [
        {"state": "queued", "url": "u1"}, {"state": "submitted", "url": "u2"}, {"state": "applying"}]})
    assert [i["url"] for i in requeue.capture(site.url)] == ["u1"]


def test_restart_when_nothing_is_running():
    assert requeue.capture("http://127.0.0.1:9") == []


# --- honest answers from the dashboard ---------------------------------------
def test_dashboard_says_so_when_an_answer_could_not_be_saved(dash, cfg):
    q = "What is your favourite build tool?"
    e = dash.engine
    e.pending_q.add(q)
    e.review_q.add(company="c", role="r", url="u", ats="x", shot="", guesses=[{"question": q, "note": ""}])
    for name in ("learned_answers", "interviews", "resume_notes", "skipped_review"):
        (cfg.root / "config" / f"{name}.json").write_text("{broken")
    key = e.pending_q.list()[0]["match"]
    for path, body in [
        ("/api/blockers", {"match": key, "action": "resolve", "answer": "make"}),
        ("/api/review", {"action": "resolve_question", "question": q, "answer": "make"}),
        ("/api/review", {"action": "skip_question", "question": q}),
        ("/api/records", {"kind": "interview", "action": "add", "fields": {"company": "x"}}),
        ("/api/documents", {"kind": "resume", "filename": "r.pdf", "fields": {"tag": "t"}}),
    ]:
        assert dash.call(path, body)[1]["ok"] is False, (path, body)
    assert len(e.pending_q.list()) == 1 and len(e.review_q.list()) == 1   # still waiting for you
    assert e.session_log == []


def test_dashboard_answer_is_saved_and_cleared_everywhere(dash):
    q = "What is your favourite build tool?"
    e = dash.engine
    e.pending_q.add(q)
    e.review_q.add(company="c", role="r", url="u", ats="x", shot="", guesses=[{"question": q, "note": ""}])
    r = dash.call("/api/review", {"action": "resolve_question", "question": q, "answer": "make"})
    assert r[1]["ok"] and e.learned.get(q) == "make"
    assert e.pending_q.list() == [] and e.review_q.list() == []


def test_the_page_tells_you_when_a_save_failed(dash, cfg):
    from playwright.sync_api import sync_playwright
    dash.engine.pending_q.add("What is your favourite build tool?")
    path = cfg.root / "config" / "learned_answers.json"
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.goto(f"http://127.0.0.1:{dash.port}/")
        page.evaluate("showView('blockers'); loadBlockers()")
        page.wait_for_selector("#blk-ans-0")
        for text, toast in (("{broken", "NOT saved"), ("[]", "Saved")):
            path.write_text(text)
            page.fill("#blk-ans-0", "make")
            page.evaluate("document.getElementById('toasts').innerHTML='';"
                          "resolveBlocker(%s,0)" % json.dumps(dash.engine.pending_q.list()[0]["match"]))
            page.wait_for_function("t=>document.getElementById('toasts').innerText.includes(t)", arg=toast)
        b.close()
    assert dash.engine.learned.get("What is your favourite build tool?") == "make"
