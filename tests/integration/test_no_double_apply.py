"""One application per job: across restarts, crashes, processes and link styles."""
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from scripts import requeue
from src.apply import applier_for
from src.discover import Job
from src.main import apply_once, job_key_from_url
from src.tracker import Tracker

GH = "https://job-boards.greenhouse.io/{}/jobs/{}"


def job(jid="1", company="acme", title="Engineer", url="", ats="greenhouse"):
    return Job(company=company, job_id=jid, title=title, location="", ats=ats,
               url=url or GH.format(company, jid), company_name=company, apply_url=GH.format(company, jid))


@pytest.fixture
def tracker(tmp_path):
    t = Tracker(tmp_path / "a.sqlite3")
    yield t
    t.close()


def status_of(db, key="acme:1"):
    with sqlite3.connect(db) as c:
        return (c.execute("SELECT status FROM applications WHERE job_key=?", (key,)).fetchone() or [None])[0]


# --- claims ------------------------------------------------------------------
def test_only_one_holder_at_a_time(tmp_path, tracker):
    other = Tracker(tmp_path / "a.sqlite3")
    assert tracker.claim(job()) and not other.claim(job())
    assert not other.claim(job("2"))                     # same company + title, other posting
    assert other.claim(job("3", title="Designer"))
    tracker.release(job())
    assert other.claim(job("2"))
    other.close()


def test_a_refused_claim_leaves_nothing_behind(tmp_path, tracker):
    other = Tracker(tmp_path / "a.sqlite3")
    assert tracker.claim(job("1")) and not other.claim(job("2"))
    tracker.release(job("1"))
    assert tracker.claim(job("2"))
    other.close()


def test_untitled_jobs_do_not_block_each_other(tracker):
    assert tracker.claim(job("1", title="(single URL)")) and tracker.claim(job("2", title="(single URL)"))


def test_a_claim_from_a_dead_process_or_long_ago_is_taken_over(tracker):
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    for pid, age in ((dead.pid, 0), (os.getpid(), 3 * 3600)):
        tracker.conn.execute("DELETE FROM claims")
        tracker.conn.execute("INSERT INTO claims VALUES ('acme:1','acme:1',?,?)", (pid, time.time() - age))
        tracker.conn.commit()
        assert tracker.claim(job())


def test_twenty_processes_worth_of_claims_give_one_winner(tmp_path):
    db = tmp_path / "a.sqlite3"
    Tracker(db).close()

    def go(_):
        t = Tracker(db)
        try:
            return t.claim(job())
        finally:
            t.close()
    with ThreadPoolExecutor(20) as ex:
        assert sum(ex.map(go, range(20))) == 1


# --- the command-line bot and the dashboard together --------------------------
def test_apply_once_skips_a_job_someone_else_is_applying_to(tmp_path, tracker):
    other = Tracker(tmp_path / "a.sqlite3")
    other.claim(job())
    ran = []
    assert apply_once(tracker, job(), lambda: ran.append(1) or ("submitted", "ok")) is None
    assert ran == [] and status_of(tmp_path / "a.sqlite3") is None
    other.close()


def test_apply_once_rechecks_what_was_finished_meanwhile(tmp_path, tracker):
    other = Tracker(tmp_path / "a.sqlite3")
    other.record(job("2"), "submitted")
    ran = []
    assert apply_once(tracker, job("1"), lambda: ran.append(1) or ("submitted", "ok")) is None
    assert apply_once(tracker, job("2"), lambda: ran.append(1) or ("submitted", "ok")) is None
    assert ran == [] and status_of(tmp_path / "a.sqlite3", "acme:2") == "submitted"
    other.close()


def test_apply_once_records_and_releases_even_after_a_crash(tmp_path, tracker):
    assert apply_once(tracker, job(), lambda: ("error", "x")) == ("error", "x")
    assert status_of(tmp_path / "a.sqlite3") == "error"
    with pytest.raises(RuntimeError):
        apply_once(tracker, job("5", title="B"), lambda: (_ for _ in ()).throw(RuntimeError()))
    assert tracker.claim(job("5", title="B"))


def test_apply_once_can_be_forced_for_a_job_you_name_yourself(tracker):
    tracker.record(job(), "submitted")
    assert apply_once(tracker, job(), lambda: ("submitted", "ok"), force=True) == ("submitted", "ok")


def test_two_dashboards_apply_once(cfg, llm, engine_cls, monkeypatch):
    applied, go = [], threading.Event()

    class Fake:
        def apply(self, j):
            applied.append(j.key)
            go.wait(5)
            return "submitted", "ok"
    monkeypatch.setattr("src.apply.applier_for", lambda *a, **k: Fake())
    a, b = engine_cls(cfg, llm), engine_cls(cfg, llm)
    a.enqueue_urls([job().url], "submit")
    for _ in range(100):
        if applied:
            break
        time.sleep(.02)
    b.enqueue_urls([job().url], "submit")
    b.q.join()
    go.set()
    a.q.join()
    assert applied == ["acme:1"] and status_of(cfg.root / "applied.sqlite3") == "submitted"


# --- killed right after Submit -------------------------------------------------
def test_the_click_is_on_disk_before_it_happens(cfg, llm):
    db, seen = cfg.root / "applied.sqlite3", []
    ap = applier_for(job(), cfg, llm)
    ap._job = job()

    class Btn:
        def click(self, timeout):
            seen.append(status_of(db))
    assert ap._click_submit(None, Btn())
    assert seen == ["submitted_unconfirmed"]


def test_no_click_when_it_cannot_be_written_down(cfg, llm, monkeypatch):
    ap = applier_for(job(), cfg, llm)
    ap._job = job()
    clicked = []
    monkeypatch.setattr("src.apply.Tracker.mark_clicked",
                        lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    with pytest.raises(sqlite3.OperationalError):
        ap._click_submit(None, type("B", (), {"click": lambda s, timeout: clicked.append(1)})())
    assert clicked == [] and ap._submit_clicked is False


def test_the_final_result_replaces_the_click_note_and_counts_one_try(tmp_path, tracker):
    tracker.mark_clicked(job())
    tracker.record(job(), "error", "form refused")
    assert tracker.conn.execute("SELECT status, attempts FROM applications").fetchall() == [("error", 1)]
    assert not tracker.already_handled("acme:1")


@pytest.mark.parametrize("manual", [True, False])
def test_a_job_killed_after_the_click_is_not_sent_again(cfg, llm, engine_cls, monkeypatch, dash, manual):
    e = dash.engine
    e.submit_mode["acme:1"] = "submit"
    if manual:
        e._manual.add("acme:1")
    e._set("acme:1", "applying", "submitting…", job())
    e._tracker.mark_clicked(job())
    items = requeue.capture(f"http://127.0.0.1:{dash.port}")
    monkeypatch.undo()                                    # a fresh process with real workers
    applied = []
    monkeypatch.setattr("src.apply.applier_for", lambda *a, **k: type(
        "F", (), {"apply": lambda s, j: applied.append(j.key) or ("submitted", "ok")})())
    from src import dashboard
    monkeypatch.setattr(dashboard.Engine, "_refresher", lambda self: None)
    monkeypatch.setattr(dashboard.Engine, "_reality_refresher", lambda self: None)
    monkeypatch.setattr("src.main.fetch_job", lambda *a: None)
    new = dashboard.Engine(cfg, llm)
    for i in items:
        new.enqueue_urls([i["url"]], i["submit_mode"], manual=i["manual"])
    new.q.join()
    assert applied == [] and status_of(cfg.root / "applied.sqlite3") == "submitted_unconfirmed"


# --- which job a link means ----------------------------------------------------
@pytest.mark.parametrize("ats,url", [("greenhouse", GH.format("acme", "1")),
                                     ("lever", "https://jobs.lever.co/acme/1"),
                                     ("ashby", "https://jobs.ashbyhq.com/acme/1")])
def test_link_and_job_agree_on_the_key(ats, url):
    assert job_key_from_url(url) == job(ats=ats).key


SITE = "https://www.acme.com/careers/job?gh_jid=1"


def test_a_company_site_link_is_recognised_as_the_recorded_job(dash):
    e = dash.engine
    e._tracker.record(job(url=SITE), "submitted_unconfirmed")
    assert dash.call("/api/retry", {"urls": [SITE], "submit": "submit"})[1]["queued"] == 1
    assert list(e.status) == ["acme:1"]


def test_restart_keeps_a_company_site_job_that_was_never_recorded(dash):
    e = dash.engine
    e.submit_mode["acme:1"] = "dry"
    e._set("acme:1", "queued", "", job(url=SITE))
    base = f"http://127.0.0.1:{dash.port}"
    items = requeue.capture(base)
    e.status.clear()
    assert requeue.requeue(base, items) == 1 and list(e.status) == ["acme:1"]


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest", "file:///etc/passwd", "https://evil.example/x",
                                 "https://evil.example/job-boards.greenhouse.io/a/jobs/1", "javascript:alert(1)",
                                 "https://job-boards.greenhouse.io.evil.example/a/jobs/1",
                                 "https://job-boards.greenhouse.io@evil.example/a/jobs/1",
                                 "http://job-boards.greenhouse.io/a/jobs/1", "https://[bad", 5, None])
def test_other_links_are_refused(dash, url):
    assert dash.call("/api/retry", {"urls": [url], "submit": "submit"})[1]["queued"] == 0


def test_a_database_error_fails_one_job_not_the_worker(cfg, llm, engine_cls, monkeypatch):
    monkeypatch.setattr("src.apply.applier_for", lambda *a, **k: type(
        "F", (), {"apply": lambda s, j: ("submitted", "ok")})())
    cfg.settings["apply_concurrency"] = 1
    real, calls = Tracker.claim, []

    def flaky(self, j):
        calls.append(j.key)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(self, j)
    monkeypatch.setattr(Tracker, "claim", flaky)
    e = engine_cls(cfg, llm)
    e.enqueue_urls([job("1").url], "submit")
    e.q.join()
    assert e.status["acme:1"]["state"] == "error"
    e.enqueue_urls([job("2").url], "submit")
    for _ in range(100):
        if e.status["acme:2"]["state"] == "submitted":
            break
        time.sleep(.03)
    assert e.status["acme:2"]["state"] == "submitted"


def test_a_review_card_stays_when_its_link_cannot_be_retried(dash):
    r = dash.engine.review_q
    r.add(company="c", role="r", url="https://evil.example/x", ats="x", shot="", guesses=[{"question": "q", "note": ""}])
    out = dash.call("/api/needs-you", {"id": r.list()[0]["id"], "action": "send"})[1]
    assert out["ok"] is False and out["error"] and len(r.list()) == 1
