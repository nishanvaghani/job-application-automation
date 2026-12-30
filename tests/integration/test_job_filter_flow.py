"""The defense filter from the search to the queue, and its page in the dashboard."""
import threading

import pytest
from playwright.sync_api import sync_playwright

from mygh_page import search_page
from src.discover import Job
from src.job_filter import JobFilter
from src.mygreenhouse import MyGreenhouse
from src.tracker import Tracker

CITIZEN = "<p>We build things.</p><p>Must be a U.S. citizen.</p>"


def job(i, company="acme", title="Software Engineer", description="A nice job."):
    return Job(company=company, job_id=str(i), title=f"{title} {i}", location="", company_name=company.title(),
               description=description, url=f"https://job-boards.greenhouse.io/{company}/jobs/{i}")


@pytest.fixture
def run(cfg, llm, engine_cls, monkeypatch):
    import src.apply
    applied = []

    class A:
        def apply(self, j):
            applied.append(j.key)
            return "submitted", "ok"
    monkeypatch.setattr(src.apply, "applier_for", lambda *a, **k: A())
    e = engine_cls(cfg, llm)

    def go(jobs, manual=False):
        monkeypatch.setattr("src.main.single_job_from_url", lambda url, *a: next(j for j in jobs if j.url == url))
        e.enqueue_urls([j.url for j in jobs], "submit", source="mygreenhouse", manual=manual)
        e.q.join()
        return applied
    go.engine = e
    return go


JOBS = [job(1, "rocketlab"), job(2, title="Engineer (TS/SCI)"), job(3, description=CITIZEN), job(4)]


def test_skipped_with_a_reason_and_recorded(run, cfg):
    assert run(JOBS) == ["acme:4"]
    for j, why in zip(JOBS, ("Rocketlab", "TS/SCI", "Must be a U.S. citizen.")):
        st = run.engine.status[j.key]
        assert st["state"] == "skipped_defense" and why in st["detail"]


def test_your_own_choice_goes_through(run):
    assert len(run(JOBS[:3], manual=True)) == 3


def test_a_post_that_was_not_loaded_is_looked_up_first(run, monkeypatch):
    monkeypatch.setattr("src.discover.fetch_job", lambda token, jid: job(jid, token, description=CITIZEN))
    assert run([job(5, description="")]) == []


def test_a_post_that_cannot_be_read_does_not_stop_the_job(run):
    assert run([job(5, description="")]) == ["acme:5"]


def test_unblocking_brings_it_back(run, cfg):
    e = run.engine
    e._cache_jobs = [job(1, "rocketlab"), job(3, description=CITIZEN)]
    run(e._cache_jobs)
    assert e.list_jobs(float("inf"))["count"] == 0 and len(e.filter_skips()) == 2
    assert e.held_by_filter() == {"rocketlab:1", "acme:3"}
    e.job_filter.unblock("rocketlab")
    assert [j["key"] for j in e.list_jobs(float("inf"))["jobs"]] == ["rocketlab:1"]
    assert run([job(1, "rocketlab")]) == ["rocketlab:1"]


def test_scan_leaves_them_out(cfg, monkeypatch):
    from src import discover as d
    asked = []
    cfg.boards = ["rocketlab", "acme", "zeta"]
    JobFilter(cfg).block("Zeta")
    monkeypatch.setattr(d, "discover", lambda boards, *a, **k: asked.extend(boards) or [job(1), job(2, title="Dev (Cleared)")])
    monkeypatch.setattr(d, "_discover_simple", lambda *a: [])
    assert [j.key for j in d.discover_all(cfg)] == ["acme:1"] and asked == ["acme"]
    JobFilter(cfg).set("on", False)
    assert len(d.discover_all(cfg)) == 2 and "rocketlab" in asked


def test_search_skips_them_without_using_up_places(cfg, fast):
    cfg.settings["discovery"] = {"title_keywords": ["Software"]}
    html = search_page([(h, ["Dallas, TX"], True, True) for h in ("rocketlab/1", "anduril/2", "acme/3", "zeta/4")])
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.route("**/*", lambda r: r.fulfill(content_type="text/html", body=html))
        mg = MyGreenhouse(cfg, None)
        urls = mg.harvest(pg, max_jobs=2)
        b.close()
    assert [u.split(".io/")[1] for u in urls] == ["acme/jobs/3", "zeta/jobs/4"]
    assert [j.key for j, why in mg.filtered] == ["rocketlab:1", "anduril:2"]


def test_search_uses_the_same_title_rules(cfg, fast):
    cfg.settings["discovery"] = {"title_keywords": ["Software"], "title_excludes_words": ["Intern"], "title_excludes": ["Internship"]}
    html = search_page([(f"acme/{i}", ["Dallas, TX"], True, True) for i in (1, 2, 3)])
    titles = ["Software Engineer, Internal Tools", "Software Engineer Intern", "Software Internship"]
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.route("**/*", lambda r: r.fulfill(content_type="text/html", body=html))
        real = pg.evaluate
        pg.evaluate = lambda js, *a: [{**c, "title": titles[int(c["href"].split("/")[-1]) - 1]} for c in real(js, *a)] if "section-title" in js else real(js, *a)
        urls = MyGreenhouse(cfg, None).harvest(pg, max_jobs=5)
        b.close()
    assert [u.split("/")[-1] for u in urls] == ["1"]


def test_the_page_says_when_the_settings_file_is_damaged(dash):
    dash.call("/api/job-filter", {"action": "block", "company": "Acme Robotics"})
    assert dash.call("/api/job-filter")[1]["damaged"] is False
    dash.engine.job_filter.path.write_text("{broken")
    s = dash.call("/api/job-filter")[1]
    assert s["damaged"] and "acmerobotics" in {c["id"] for c in s["companies"]}
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.goto(f"http://127.0.0.1:{dash.port}/")
        pg.click("[data-view=filters]")
        pg.wait_for_selector("#jfdamaged:visible", timeout=5000)
        b.close()


def test_skips_from_the_search_are_listed_but_never_replace_a_real_result(run, cfg):
    e = run.engine
    t = Tracker(cfg.root / "applied.sqlite3")
    t.record(job(1, "rocketlab"), "submitted", "sent")
    e.record_filtered([(job(1, "rocketlab"), "why"), (job(2, "rocketlab"), "why")])
    assert e._prev_statuses() == {"rocketlab:1": "submitted", "rocketlab:2": "skipped_defense"}


# ------------------------------------------------------------------ the page
def test_api(dash):
    g = lambda: dash.call("/api/job-filter")[1]
    p = lambda **b: dash.call("/api/job-filter", b)
    s = g()
    assert s["on"] and s["read"] and any(c["id"] == "rocketlab" for c in s["companies"]) and s["skipped"] == []
    assert p(action="block", company="Acme Robotics")[1]["ok"] and p(action="unblock", company="rocketlab")[1]["ok"]
    ids = {c["id"] for c in g()["companies"]}
    assert "acmerobotics" in ids and "rocketlab" not in ids
    assert p(action="set", key="read", on=False)[1]["ok"] and g()["read"] is False
    for bad in ({"action": "block", "company": ""}, {"action": "set", "key": "x", "on": True}, {"action": "boom"}, {}):
        assert p(**bad)[1]["ok"] is False
    assert p(action="set", key="on", on="yes")[0] == 400 and p(action="block", company=[1])[0] == 400
    assert g()["on"] is True


def test_companies_show_their_real_name(dash):
    Tracker(dash.engine.db).record(Job("shield-ai", "1", "Dev", "", "", company_name="Shield AI, Inc."), "submitted", "")
    c = {c["id"]: c["name"] for c in dash.call("/api/job-filter")[1]["companies"]}
    assert c["shieldai"] == "Shield AI, Inc." and c["rocketlab"] == "rocketlab"


def test_many_people_changing_it_at_once_lose_nothing(dash):
    ts = [threading.Thread(target=dash.call, args=("/api/job-filter", {"action": "block", "company": f"Company {i}"})) for i in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert {f"company{i}" for i in range(12)} <= {c["id"] for c in dash.call("/api/job-filter")[1]["companies"]}


def test_other_sites_cannot_change_it(dash):
    assert dash.call("/api/job-filter", {"action": "set", "key": "on", "on": False}, headers={"Origin": "https://evil.com"})[0] == 403


def test_the_page(dash, monkeypatch):
    evil = "<img src=x onerror=window.PWN=1>"
    Tracker(dash.engine.db).record(job(7, "rocketlab", title=evil), "skipped_defense", "Blocked company: " + evil)
    monkeypatch.setattr("src.main.single_job_from_url", lambda url, *a: job(7, "rocketlab"))
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.set_default_timeout(5000)
        pg.on("dialog", lambda d: d.accept())
        pg.goto(f"http://127.0.0.1:{dash.port}/")
        pg.click("[data-view=filters]")
        pg.fill("#jfadd", "Acme Robotics")
        pg.press("#jfadd", "Enter")
        pg.wait_for_selector("#jfcompanies >> text=Acme Robotics")
        pg.fill("#jfq", "Rocket  Lab")
        pg.click("#jfcompanies .chip:visible >> nth=0")
        pg.wait_for_function("!jf.companies.some(c=>c.id==='rocketlab')")
        pg.uncheck("#jfread")
        pg.wait_for_function("jf.read===false")
        assert pg.is_checked("#jfon") and "onerror" in pg.inner_text("#jfskipped") and pg.evaluate("window.PWN") is None
        pg.click("#jfskipped button")
        pg.wait_for_timeout(500)
        b.close()
    f = dash.engine.job_filter
    assert f.on and not f.read and "Acme Robotics" in [c["name"] for c in f.companies()]
    assert [v["manual"] for v in dash.engine.waiting()] == [True]
