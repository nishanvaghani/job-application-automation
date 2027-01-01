"""Interview and Visa entries that are too long are refused, and what was typed is kept."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from playwright.sync_api import sync_playwright

KINDS = [("interview", "company", "interviews", "iv", "openInterviewForm()", "saveInterview()"),
         ("visa", "label", "visa", "vz", "openVisaForm()", "saveVisa()")]


def records(dash, kind, action, **rest):
    return dash.call("/api/records", {"kind": kind, "action": action, **rest})


@pytest.mark.parametrize("kind,name", [k[:2] for k in KINDS])
def test_too_long_is_refused_on_add_and_update(dash, kind, name):
    code, d = records(dash, kind, "add", fields={name: "Acme", "notes": "n" * 1000})
    assert code == 200 and d["ok"]
    rid = d["record"]["id"]
    store = {"interview": dash.engine.interviews, "visa": dash.engine.visa}[kind]
    before = store.list()
    for fields in ({name: "x" * 201}, {name: "Acme", "notes": "n" * 1001}):
        for action in ("add", "update"):
            code, d = records(dash, kind, action, id=rid, fields=fields)
            assert code == 400
    assert store.list() == before


def test_one_users_long_entry_does_not_stop_the_others(dash):
    bodies = [{"company": f"c{i}", "notes": "n" * (5000 if i % 2 else 50)} for i in range(20)]
    with ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(lambda f: records(dash, "interview", "add", fields=f)[0], bodies))
    assert codes == [400 if i % 2 else 200 for i in range(20)]
    assert {r["company"] for r in dash.engine.interviews.list()} == {f"c{i}" for i in range(0, 20, 2)}


def test_the_form_says_so_and_keeps_the_text(dash):
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.set_default_timeout(5000)
        page.goto(f"http://127.0.0.1:{dash.port}/")
        for kind, name, view, pre, open_form, save in KINDS:
            store = {"interview": dash.engine.interviews, "visa": dash.engine.visa}[kind]
            page.evaluate(f"showView('{view}');{open_form}")
            page.fill(f"#{pre}-{name}", "Acme")
            page.fill(f"#{pre}-notes", "n" * 1500)
            page.evaluate(save)
            page.wait_for_selector("#toasts >> text=Notes is too long: 1,500 characters, and the limit is 1,000")
            assert page.input_value(f"#{pre}-notes") == "n" * 1500 and store.list() == []
            page.fill(f"#{pre}-notes", "n" * 1000)
            page.evaluate(save)
            page.wait_for_selector(f"#{pre}-notes", state="hidden")
            assert len(store.list()) == 1
        b.close()


def test_invented_fields_are_refused_and_change_nothing(dash):
    rid = records(dash, "visa", "add", fields={"label": "Permit"})[1]["record"]["id"]
    before = dash.engine.visa.list()
    for fields in ({f"k{i}": "v" for i in range(5000)}, {"label": "a", "id": "other"}, {"company": "interview field"}):
        for action in ("add", "update"):
            assert records(dash, "visa", action, id=rid, fields=fields)[0] == 400
    assert dash.engine.visa.list() == before


@pytest.mark.parametrize("kind,view,file", [("resume", "resumes", "My_Resume.pdf"), ("cover_letter", "coverletters", "Cover Letter.pdf")])
def test_resume_and_cover_letter_notes(dash, cfg, kind, view, file):
    (cfg.root / file).write_bytes(b"%PDF-")
    save = lambda name=file, **f: dash.call("/api/documents", {"kind": kind, "filename": name, "fields": f})[0]
    mine = lambda: next(d for d in dash.engine.docs.list(kind) if d["filename"] == file)
    assert save(tag="t" * 200, notes="n" * 1000, active=True) == 200
    before = mine()
    assert before["notes"] == "n" * 1000 and before["active"]
    assert [save(tag="t" * 201), save(notes="n" * 1001), save(other="x"), save("f" * 256 + ".pdf", tag="t")] == [400] * 4
    assert mine() == before
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.set_default_timeout(5000)
        page.goto(f"http://127.0.0.1:{dash.port}/")
        page.evaluate(f"showView('{view}')")
        box = page.locator(f"#view-{view} .card", has_text=file).get_by_placeholder("Notes")
        box.fill("n" * 1500)
        box.press("Tab")
        page.wait_for_selector("#toasts >> text=Notes is too long: 1,500 characters, and the limit is 1,000")
        assert box.input_value() == "n" * 1500
        box.fill("short")
        box.press("Tab")
        page.wait_for_selector("#toasts >> text=Saved")
        b.close()
    assert mine()["notes"] == "short"
