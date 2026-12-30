"""Signing in must not stall on code boxes that Greenhouse has already taken away."""
import time

import pytest
from playwright.sync_api import sync_playwright

from src.mygreenhouse import MyGreenhouse


def sign_in_page(good="ABCD1234", move_on_ms=300, auto=True):
    return f"""<body><div id=a><input type=email><button id=send>Send security code</button></div><script>
const $=i=>document.getElementById(i);
$('send').onclick=()=>{{ $('a').innerHTML=[...Array(8).keys()].map(i=>`<input maxlength=1 data-test-id=security-input-${{i}}>`).join('');
 const b=[...document.querySelectorAll('input')];
 b.forEach((x,i)=>x.oninput=()=>{{ if(x.value&&b[i+1]) b[i+1].focus();
  if({str(auto).lower()} && b.every(y=>y.value)) send(b) }}); const v=document.createElement('button'); v.textContent='Submit'; v.onclick=()=>send(b); $('a').append(v) }};
let wrong=0;     // like the real site: a full code is sent by itself, and 3 wrong ones lock you out
function send(b) {{ const c=b.map(y=>y.value).join(''); fetch('/users/submit_code',{{method:'POST',body:c}});
 if(c!='{good}') {{ if(++wrong>=3) $('a').innerHTML='Too many attempts'; return }}
 setTimeout(()=>{{ $('a').innerHTML='Signing in'; setTimeout(()=>history.pushState(0,'','/home'),{move_on_ms}) }},900) }}
</script>"""


class Codes:
    def __init__(self, *codes):
        self.codes = list(codes)

    def fetch_candidates(self, *a, fresh_only=False, **k):
        assert fresh_only                    # an old code can only be wrong here
        return self.codes


@pytest.fixture
def sign_in(cfg):
    cfg.profile["email"] = "sam@example.com"

    def go(html, *codes):
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            go.sent = []

            def serve(r):                                   # never the real site
                if r.request.method == "POST":
                    go.sent.append(r.request.post_data)
                r.fulfill(content_type="text/html", body=html)
            pg.route("**/*", serve)
            start = time.time()
            ok = MyGreenhouse(cfg, Codes(*codes)).login(pg)
            took = time.time() - start
            b.close()
        return ok, took
    return go


def test_boxes_that_vanish_do_not_stall(sign_in):
    ok, took = sign_in(sign_in_page(), "ABCD1234")
    assert ok and took < 20
    assert sign_in.sent == ["ABCD1234"]                     # once, not twice


def test_page_that_waits_for_the_button(sign_in):
    ok, _ = sign_in(sign_in_page(auto=False), "ABCD1234")
    assert ok and sign_in.sent == ["ABCD1234"]


def test_no_new_code_means_no_attempt(sign_in, capsys):
    ok, _ = sign_in(sign_in_page())
    assert not ok and sign_in.sent == [] and "no new security code" in capsys.readouterr().out


def test_wrong_code_first_then_the_right_one(sign_in):
    ok, took = sign_in(sign_in_page(), "WRONG999", "ABCD1234")
    assert ok and took < 40


def test_slow_move_to_the_next_page_is_waited_for(sign_in):
    # Longer than the wait for one code: the other codes must not be used up meanwhile.
    ok, took = sign_in(sign_in_page(move_on_ms=15000), "ABCD1234", "WRONG999")
    assert ok and took < 45


def test_only_wrong_codes_fails(sign_in):
    ok, took = sign_in(sign_in_page(), "WRONG999")
    assert not ok and took < 40
