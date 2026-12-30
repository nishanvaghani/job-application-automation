"""The resume must really be attached before Submit is clicked. The fake form acts
like Greenhouse's (checked on real forms): until its scripts are ready AND it has
fetched its upload permission a chosen file is lost, choosing the same file again
does nothing, and clearing the box jams it for good."""
import pytest

from src.apply import GreenhouseApplier
from src.ashby import AshbyApplier
from src.discover import Job
from src.lever import LeverApplier

pytestmark = pytest.mark.usefixtures("fast")


def box(kind, label, accept=".pdf,.doc,.docx,.txt,.rtf"):
    return f"""<div role=group class=file-upload><div class="label upload-label">{label}*</div>
    <div class=file-upload__wrapper><div><button type=button>Attach</button>
    <label for={kind}>Attach</label><input id={kind} type=file accept="{accept}"></div></div></div>"""


def form(ready_ms=0, accepts=True, marker=True, lose=0, on_submit="ok", permit_ms=0):
    """ready_ms: when the scripts take over. marker: page says it is server-rendered.
    permit_ms: how much later the upload permission arrives.
    accepts: False = the uploader never works. lose: first N uploads fail."""
    return f"""{'<script>window.__remixContext = {}</script>' if marker else ''}
    <div><label for=first_name>First Name</label><input id=first_name type=text></div>
    <div><label for=last_name>Last Name</label><input id=last_name type=text></div>
    <div><label for=email>Email</label><input id=email type=text></div>
    {box('resume', 'Resume/CV')}{box('cover_letter', 'Cover Letter')}
    <button type=button id=go>Submit application</button><div id=msg></div>
    <script>
    let lose = {lose}, permit = false; window.uploads = [];
    setTimeout(() => fetch('/presigned_fields').then(() => permit = true), {ready_ms} + {permit_ms});
    function hydrate(el) {{
      let last = el.value; el['__reactProps$x'] = {{}};
      el._valueTracker = {{ setValue: v => last = v }};
      el.addEventListener('change', () => {{
        if (el.value === last) return;      // same value as before: ignored
        last = el.value;
        if (!permit || !{str(accepts).lower()}) return;
        if (!el.files.length) {{ el.closest('.file-upload').innerHTML = 'jammed'; return; }}
        if (lose-- > 0) return;
        const name = el.files[0].name; window.uploads.push(el.id + ':' + name);
        el.closest('.file-upload').innerHTML = '<div>' + el.id + '</div><p>' + name + '</p>';
      }});
    }}
    setTimeout(() => document.querySelectorAll('input[type=file]').forEach(hydrate), {ready_ms});
    document.getElementById('go').onclick = async () => {{
      const say = t => document.getElementById('msg').innerText = t;
      if ('{on_submit}' === 'drop-once' && !window.dropped) {{
        window.dropped = 1;
        document.querySelector('.file-upload').outerHTML = `{box('resume', 'Resume/CV')}`;
        hydrate(document.getElementById('resume'));
      }}
      if (document.getElementById('resume')) {{ say('Resume/CV is required.'); return; }}
      await fetch('/submit', {{method: 'POST', body: window.uploads.join(',')}});
      say('Application submitted. Thank you!');
    }};
    </script>"""


@pytest.fixture
def run(cfg, llm, site):
    def _run(html, cls=GreenhouseApplier, auto=True, ats="greenhouse"):
        site.pages["/apply"] = html
        cfg.settings["auto_submit"] = auto
        return cls(cfg, llm).apply(Job(
            company="acme", job_id="1", title="Engineer", location="", url=site.url + "/apply",
            apply_url=site.url + "/apply", ats=ats, company_name="Acme"))
    return _run


@pytest.mark.parametrize("ready_ms", [0, 2500])
def test_resume_attached_even_when_the_page_gets_ready_late(run, site, ready_ms):
    assert run(form(ready_ms))[0] == "submitted"
    assert len(site.submits) == 1 and "resume:resume.pdf" in site.submits[0]


def test_a_lost_file_is_noticed_and_attached_again(run, site):
    """No sign that the page isn't ready: only checking afterwards can catch it."""
    assert run(form(2500, marker=False))[0] == "submitted"
    assert site.submits == ["resume:resume.pdf"]


def test_one_failed_upload_is_retried(run, site):
    assert run(form(lose=1))[0] == "submitted"
    assert "resume:resume.pdf" in site.submits[0]


def test_never_submits_without_the_resume(run, site):
    status, detail = run(form(accepts=False))
    assert status == "error" and "resume" in detail.lower()
    assert site.submits == []


def test_a_form_that_lost_the_resume_on_submit_is_fixed_not_called_sent(run, site):
    assert run(form(on_submit="drop-once"))[0] == "submitted"
    assert len(site.submits) == 1 and "resume:resume.pdf" in site.submits[0]


def test_dry_run_attaches_too_and_sends_nothing(run, site):
    assert run(form(2500), auto=False)[0] == "dry_run"
    assert site.submits == []


@pytest.mark.parametrize("marker", [True, False])
def test_waits_for_the_upload_permission(run, site, marker):
    assert run(form(300, permit_ms=2000, marker=marker))[0] == "submitted"
    assert site.submits == ["resume:resume.pdf"]


@pytest.mark.parametrize("ready_ms", [0, 2500])
def test_cover_letter_goes_in_its_own_box(run, site, cfg, ready_ms):
    (cfg.root / "data" / "letter.pdf").write_bytes(b"%PDF-1.4 fake")
    cfg.profile["cover_letter_path"] = "data/letter.pdf"
    assert run(form(ready_ms))[0] == "submitted"
    assert site.submits == ["resume:resume.pdf,cover_letter:letter.pdf"]


def test_a_retried_resume_never_lands_in_the_cover_letter_box(run, site, cfg):
    (cfg.root / "data" / "letter.pdf").write_bytes(b"%PDF-1.4 fake")
    cfg.profile["cover_letter_path"] = "data/letter.pdf"
    assert run(form(1500, marker=False, permit_ms=1500))[0] == "submitted"
    assert site.submits == ["resume:resume.pdf,cover_letter:letter.pdf"]


def test_missing_cover_letter_upload_does_not_stop_the_application(run, site):
    assert run(form())[0] == "submitted"
    assert "cover_letter" not in site.submits[0]


@pytest.mark.parametrize("cls,ats,name", [(LeverApplier, "lever", "name=name"),
                                          (AshbyApplier, "ashby", "id=_systemfield_name")])
def test_other_boards_never_send_a_required_resume_box_empty(run, site, monkeypatch, cls, ats, name):
    html = f"""<form onsubmit="event.preventDefault(); fetch('/submit',{{method:'POST',body:'x'}})" novalidate>
    <label>Name<input {name} type=text></label><label>Resume<input type=file name=resume required
    onchange="this.value=''"></label><button type=submit>Submit application</button></form>"""
    status, detail = run(html, cls, ats=ats)
    assert status == "error" and "resume" in detail.lower()
    assert site.submits == []


def test_a_job_ad_saying_resume_is_required_is_not_an_error(run, site):
    """Sent but never confirmed, on a page that hides the filename: it may have
    reached the employer, so it must stay "maybe sent", never be sent again."""
    html = """<p>A resume is required for this role.</p>
    <div><label for=first_name>First Name</label><input id=first_name type=text></div>
    <div><input type=file id=resume></div>
    <button type=button onclick="fetch('/submit',{method:'POST',body:'x'})">Submit application</button>"""
    assert run(html)[0] == "submitted_unconfirmed"
    assert len(site.submits) == 1


def test_a_form_that_empties_the_box_but_shows_the_name_is_fine(run, site):
    html = """<form novalidate onsubmit="event.preventDefault();
      fetch('/submit',{method:'POST',body:'x'}).then(()=>msg.innerText='Application submitted. Thank you!')">
    <label>Name<input name=name type=text></label><div id=n></div>
    <div><input type=file name=resume required
      onchange="if(this.files.length){n.innerText=this.files[0].name;this.value=''}"></div>
    <button type=submit>Submit application</button><div id=msg></div></form>"""
    assert run(html, LeverApplier, ats="lever")[0] == "submitted"
    assert len(site.submits) == 1


def test_resume_never_goes_into_a_lone_cover_letter_box(run, site):
    html = form().replace(box("resume", "Resume/CV"), "")
    assert run(html)[0] == "submitted"
    assert "cover_letter:resume.pdf" not in site.submits[0]
