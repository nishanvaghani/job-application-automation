"""Which option gets clicked, in the extension and on Ashby's button questions."""
from pathlib import Path

import pytest

from src.ashby import AshbyApplier
from src.discover import Job

SRC = (Path(__file__).resolve().parents[2] / "extension" / "content.js").read_text()
JOB = Job(company="acme", job_id="1", title="Engineer", location="", url="u", ats="ashby")


def fn(name):
    i = SRC.index(f"function {name}(")
    i = SRC.rindex("\n", 0, i) + 1
    return SRC[i:SRC.index("\n  }\n", i) + 5]


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b.new_page()
        b.close()


CASES = [("Male", ["Female", "Male"], "Male"), ("Male", ["Female", "Man"], None),
         ("No", ["Not sure", "No, I do not"], "No, I do not"), ("No", ["Unknown", "None"], None),
         ("Yes, I am currently authorized", ["No", "Yes"], "Yes"), ("Not sure", ["No", "Yes"], None),
         ("United States of America", ["Canada", "United States"], "United States"),
         ("States", ["United States", "The States"], None), ("C", ["C++", "C#"], None)]


@pytest.mark.parametrize("want,opts,ok", CASES)
@pytest.mark.parametrize("kind", ["select", "radio", "aria", "combo"])
def test_extension_picks_the_right_option_or_none(page, kind, want, opts, ok):
    lib = ("const WIDGET_WAIT_MS=200;const cleanText=s=>(s||'').replace(/\\s+/g,' ').trim();"
           "const optionLabel=i=>(i.closest('label')||i).innerText;const waitFor=async f=>f();"
           + "".join(fn(n) for n in ("bestOption", "setSelectValue", "clickBestRadio", "clickBestAriaRadio",
                                     "ensureOpen", "ensureClosed", "clickComboboxOption")))
    html, run = {
        "select": ("<select id=s><option>--</option>" + "".join(f"<option>{o}</option>" for o in opts) + "</select>",
                   "const s=document.getElementById('s');return setSelectValue(s,w)?s.value:null"),
        "radio": ("".join(f"<label><input type=radio name=r value='{o}'>{o}</label>" for o in opts),
                  "clickBestRadio([...document.querySelectorAll('input')],w);"
                  "return (document.querySelector('input:checked')||{}).value||null"),
        "aria": ("".join(f"<div role=radio onclick='window.C=this.innerText'>{o}</div>" for o in opts),
                 "window.C=null;await clickBestAriaRadio([...document.querySelectorAll('[role=radio]')],w);return window.C"),
        "combo": ("<button id=t aria-expanded=true></button><div role=listbox>" + "".join(
            f"<div role=option onclick='window.C=this.innerText'>{o}</div>" for o in opts) + "</div>",
            "window.C=null;await clickComboboxOption(document.getElementById('t'),w);return window.C"),
    }[kind]
    page.set_content(html)
    assert page.evaluate("([js,w])=>new (Object.getPrototypeOf(async function(){}).constructor)('w',js)(w)",
                         [lib + run, want]) == ok


@pytest.mark.parametrize("want,opts,ok", [
    ("Male", ["Female", "Male"], "Male"), ("Male", ["Female", "Man"], None),
    ("No", ["Not sure", "No, I do not"], "No, I do not"), ("No", ["Unknown", "None"], None)])
def test_ashby_buttons(page, cfg, llm, monkeypatch, want, opts, ok):
    page.set_content("<script>window.C=null</script><div><label>Pick one</label><div class=_yesno_x><button></button>"
                     + "".join(f"<button onclick='window.C=this.innerText'>{o}</button>" for o in opts) + "</div></div>")
    ap = AshbyApplier(cfg, llm)
    monkeypatch.setattr(ap, "_resolve", lambda *a, **k: want)
    filled, _ = ap._fill_button_groups(page, JOB)
    if not ok:
        ap._fill_button_groups(page, JOB)      # the re-check before Submit
    assert page.evaluate("window.C") == ok
    assert filled == (1 if ok else 0) and len(ap._uncertain) == (0 if ok else 1)


def test_ashby_second_pass_does_not_unclick_a_longer_option(page, cfg, llm, monkeypatch):
    page.set_content("""<div><label>Pick one</label><div class=_yesno_x><button>Yes</button>
      <button id=n onclick="this.setAttribute('aria-pressed', this.getAttribute('aria-pressed')!=='true')">No, I do not</button>
      </div></div>""")
    ap = AshbyApplier(cfg, llm)
    monkeypatch.setattr(ap, "_resolve", lambda *a, **k: "No")
    ap._fill_button_groups(page, JOB)
    ap._fill_button_groups(page, JOB)
    assert page.get_attribute("#n", "aria-pressed") == "true"
