"""The MyGreenhouse search must really select the place and the date, or queue nothing."""
import pytest
from playwright.sync_api import sync_playwright

from mygh_page import search_page
from src.mygreenhouse import MyGreenhouse, SearchFilterError

pytestmark = pytest.mark.usefixtures("fast")
US, US_OLD, NOWHERE, INDIA = (("a/1", ["Dallas, TX"], True, True), ("b/2", ["Austin, TX"], True, False),
                              ("razorpay/3", ["In person"], False, True), ("c/4", ["Bengaluru, KA"], False, True))
ALL = [US, US_OLD, NOWHERE, INDIA]


@pytest.fixture
def search(cfg):
    cfg.settings["discovery"] = {"title_keywords": ["Software"], "locations": ["United States", "Remote"]}

    def go(html, **kw):
        go.sent, go.url, go.refused = [], "", 0
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()

            def serve(r):                                   # never the real site
                if r.request.method != "GET":
                    go.sent.append(r.request.url)
                if "/limited" in r.request.url:
                    go.refused += 1
                    return r.fulfill(status=429 if "429" in r.request.url else 200, body="")
                r.fulfill(content_type="text/html", body=html)
            pg.route("**/*", serve)
            go.mg = MyGreenhouse(cfg, None)
            try:
                return [u.split(".io/")[1] for u in go.mg.harvest(pg, **kw)]
            finally:
                go.url = pg.url
                b.close()
    return go


def test_blank_location_really_selects_the_united_states(search):
    # "razorpay/3" names no place, so only Greenhouse's own filter can drop it.
    assert search(search_page(ALL)) == ["a/jobs/1"]
    assert "location=United+States&" in search.url + "&" and "date_posted=past_day" in search.url
    assert search.sent == []                                # the form below was not touched


@pytest.mark.parametrize("typed,chosen", [("Dallas, TX", "Dallas%2C+Texas%2C+United+States"), ("texas", "Texas%2C+United+States"),
                                          ("Georgia", "Georgia%2C+United+States"), ("USA", "United+States"),
                                          ("Dallas", "Dallas%2C+Texas%2C+United+States")])
def test_typed_place_is_the_one_selected(search, typed, chosen):
    search(search_page(ALL), location=typed)
    assert f"location={chosen}&" in search.url + "&"


def test_slow_place_list(search):
    assert search(search_page(ALL, delay=2500)) == ["a/jobs/1"]


def test_longer_date_window(search):
    assert search(search_page(ALL), date_posted="5") == ["a/jobs/1", "b/jobs/2"]
    assert "past_five_days" in search.url


@pytest.mark.parametrize("html,kw,says", [
    (search_page(ALL), {"location": "Dallsa"}, "Dallsa"),
    (search_page(ALL), {"location": "Remote"}, "Remote"),
    (search_page(ALL, location_box=False), {}, "United States"),
    (search_page(ALL, ignores_location=True), {}, "United States"),
    (search_page(ALL, date_button=False), {}, "Within 1 day")])
def test_nothing_is_collected_when_a_filter_cannot_be_set(search, html, kw, says):
    with pytest.raises(SearchFilterError, match=says):
        search(html, **kw)


def test_dashboard_says_why_and_queues_nothing(cfg, llm, engine_cls, monkeypatch):
    import src.apply
    monkeypatch.setattr(src.apply.GreenhouseApplier, "_launch_browser", lambda self, pw: pw.chromium.launch())
    monkeypatch.setattr(MyGreenhouse, "login", lambda *a, **k: True)

    def fail(*a, **k):
        raise SearchFilterError("Greenhouse has no place called “Dallsa”.")
    monkeypatch.setattr(MyGreenhouse, "harvest", fail)
    e = engine_cls(cfg, llm)
    e._mygh_worker("software engineer", "submit", location="Dallsa")
    assert e.mygh_state == "error" and e.mygh_msg.startswith("Greenhouse has no place called “Dallsa”.")
    assert "Nothing was queued" in e.mygh_msg and not e.status


MANY = [(f"co/{i}", ["Dallas, TX"], True, True) for i in range(1, 61)]


def test_reads_past_the_first_twelve_jobs(search):
    assert search(search_page(MANY), max_jobs=200) == [f"co/jobs/{i}" for i in range(1, 61)]


def test_never_more_than_the_maximum(search):
    assert search(search_page(MANY), max_jobs=25) == [f"co/jobs/{i}" for i in range(1, 26)]


def test_short_and_empty_lists_end(search):
    assert search(search_page([US]), max_jobs=25) == ["a/jobs/1"]
    assert search(search_page([INDIA]), max_jobs=25) == []


@pytest.mark.parametrize("says", ["Too many requests. Please wait 1 minute to scroll more.", ""])
def test_waits_when_greenhouse_says_slow_down_then_reads_the_rest(search, says):
    told = []
    got = search(search_page(MANY, limit_after=2, says=says), max_jobs=200, progress=told.append)
    assert got == [f"co/jobs/{i}" for i in range(1, 61)]
    assert search.refused <= 4                              # it stood still instead of asking again and again
    assert any("wait" in t and "36 listings" in t for t in told)
    assert search.mg.note == ""                             # nothing was missed


def test_gives_up_when_the_limit_never_lifts_and_says_so(search):
    got = search(search_page(MANY, limit_after=2, limit_ms=10**9), max_jobs=200)
    assert got == [f"co/jobs/{i}" for i in range(1, 37)]
    assert "first 36 listings" in search.mg.note


def test_first_page_refused_is_opened_again(search):
    assert search(search_page([US], first_refused=True), max_jobs=25) == ["a/jobs/1"]
    assert search.refused == 1 and search.mg.note == ""


def test_a_limit_that_keeps_coming_back_does_not_hold_the_search_for_hours(search, monkeypatch):
    monkeypatch.setattr("src.mygreenhouse.SLOW_DOWN_TOTAL", 2)
    got = search(search_page(MANY, limit_after=1), max_jobs=200)
    assert 12 < len(got) < 60 and f"first {len(got)} listings" in search.mg.note


def test_no_wait_when_there_is_no_limit(search):
    told = []
    search(search_page(MANY), max_jobs=200, progress=told.append)
    assert not any("slow down" in t for t in told) and search.mg.note == ""


def test_dashboard_tells_you_the_list_was_cut_short(cfg, llm, engine_cls, monkeypatch):
    import src.apply
    monkeypatch.setattr(src.apply.GreenhouseApplier, "_launch_browser", lambda self, pw: pw.chromium.launch())
    monkeypatch.setattr(MyGreenhouse, "login", lambda *a, **k: True)
    found = []

    def harvest(self, *a, **k):
        self.note = "Only the first 36 listings were read."
        return found
    monkeypatch.setattr(MyGreenhouse, "harvest", harvest)
    monkeypatch.setattr(engine_cls, "enqueue_urls", lambda self, urls, *a, **k: len(urls))
    e = engine_cls(cfg, llm)
    for found[:] in ([], ["https://job-boards.greenhouse.io/a/jobs/1"]):
        e._mygh_worker("software engineer", "submit")
        assert e.mygh_state == "done" and e.mygh_msg.endswith("Only the first 36 listings were read.")


def test_employers_and_other_sites_cannot_make_the_search_wait(search):
    told = []
    html = search_page([US]).replace("<h4>Software Engineer</h4>", "<h4>Software: too many requests, wait 5 minutes</h4>")
    html += "<script>setTimeout(()=>fetch('https://evilgreenhouse.io/limited/429',{mode:'no-cors'}),250)</script>"
    assert search(html, max_jobs=25, progress=told.append) == ["a/jobs/1"]
    assert search.refused and not any("slow down" in t for t in told)
