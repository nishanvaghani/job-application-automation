"""A code is typed into a form only if Greenhouse really sent it, for this company."""
import base64
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from src import email_verify
from src.email_verify import EmailCodeFetcher, _company_in_subject, _is_code_email

SUBJECT = "Security code for your application to {}"
MAIL, JOBS = "us.greenhouse-mail.io", "us.greenhouse-jobs.com"


def auth(domain, result="pass", mailfrom="bounce@x.io"):
    return (f"mx.google.com;\r\n dkim=pass header.i=@{domain} header.s=mailgun;\r\n spf=pass (google.com: ok) "
            f"smtp.mailfrom={mailfrom};\r\n dmarc={result} (p=NONE sp=NONE dis=NONE) header.from={domain}")


@pytest.mark.parametrize("sender,checked", [
    (f"Greenhouse <no-reply@{MAIL}>", MAIL),
    ("no-reply@eu.greenhouse-mail.io", "eu.greenhouse-mail.io"),
    (f"MyGreenhouse <login@{JOBS}>", JOBS),
    ("no-reply@greenhouse.io", "greenhouse.io"),
])
def test_greenhouse_is_trusted(sender, checked):
    assert _is_code_email(sender, SUBJECT.format("Acme"), auth(checked))


@pytest.mark.parametrize("sender,results", [
    ("Costco <no-reply@costco.com>", auth("costco.com")),
    ("Greenhouse <code@evil.com>", auth("evil.com")),
    (f'"no-reply@{MAIL}" <code@evil.com>', auth("evil.com")),
    ("no-reply@greenhouse-mail.io.evil.com", auth("greenhouse-mail.io.evil.com")),
    ("no-reply@notgreenhouse-mail.io", auth("notgreenhouse-mail.io")),
    (f"no-reply@{MAIL}", auth(MAIL, "fail")),                   # a forged From address
    (f"no-reply@{MAIL}", auth("evil.com")),
    (f"no-reply@{MAIL}", ""),
    (f"no-reply@{MAIL}", "evil.com; dmarc=pass header.from=" + MAIL),
    (f"no-reply@{MAIL}", auth(MAIL, "fail", f'"a; dmarc=pass header.from={MAIL}"@evil.com')),
    (f"no-reply@{MAIL}", f'mx.google.com; dmarc=fail header.from={MAIL}; spf=pass smtp.mailfrom="; dmarc=pass header.from={MAIL}"'),
    ("", ""),
])
def test_everyone_else_is_not(sender, results):
    assert not _is_code_email(sender, SUBJECT.format("Acme"), results)


def test_other_mail_from_greenhouse_is_not_a_code():
    assert not _is_code_email(f"no-reply@{MAIL}", "Thank you for applying to Acme", auth(MAIL))


@pytest.mark.parametrize("company,name", [
    ("air", "fairlife"), ("weave", "CoreWeave"), ("zoo", "ZoomInfo Technologies LLC"), ("nix", "Phizenix"),
    ("eve", "Hyundai AutoEver America"), ("compa", "AFC Companies"), ("security", "Acme"), ("code", "Acme"), ("", "Acme"),
])
def test_part_of_a_word_is_another_company(company, name):
    assert not _company_in_subject(company, SUBJECT.format(name))


@pytest.mark.parametrize("company,name", [
    ("fairlife", "fairlife"), ("Air", "Air"), ("lyrahealth", "Lyra Health"), ("CFD Research", "CFD Research Corporation"),
    ("thefarmersdog", "The Farmer's Dog"), ("farmersdog", "The Farmer’s Dog"), ("hpiq", "HP IQ"),
    ("hyundaiautoeveramerica", "Hyundai AutoEver America [production]"), ("Aspyr Media, Inc.", "Aspyr Media, Inc."),
    ("acmeinc", "Acme, Inc"), ("Nestlé", "Nestlé"), ("株式会社メルカリ", "株式会社メルカリ"),
])
def test_the_same_company_written_another_way(company, name):
    assert _company_in_subject(company, SUBJECT.format(name))


def test_my_greenhouse_sign_in_and_thank_you_mails_still_match():
    assert _company_in_subject("mygreenhouse", "Here's your MyGreenhouse security code")
    assert _company_in_subject("Acme", "Thank you for applying to Acme")
    assert _company_in_subject("Acme", "Acme received your application to join")


# ------------------------------------------------------------- the whole inbox
NOW = datetime.now(timezone.utc)
INBOX = [       # newest first: a forger floods you with codes just after you click Submit
    (f"no-reply@{MAIL}", auth(MAIL, "fail"), "Acme", "FORGED11"),
    ("Greenhouse <code@evil.com>", auth("evil.com"), "Acme", "EVILXX22"),
    (f"no-reply@{MAIL}", auth(MAIL), "Acmeology", "OTHERX33"),
    (f"Greenhouse <no-reply@{MAIL}>", auth(MAIL), "Acme", "RIGHTX44"),
]


@pytest.fixture(params=["gmail", "imap"])
def inbox(request, monkeypatch):
    f = EmailCodeFetcher.__new__(EmailCodeFetcher)
    f.asked = []
    times = [NOW + timedelta(seconds=40 - i) for i in range(len(INBOX))]
    if request.param == "gmail":
        class Reply:
            def __init__(self, data): self.data = data
            def json(self): return self.data
            def raise_for_status(self): pass

        def get(url, params=None, **k):
            if url.endswith("/messages"):
                f.asked.append(params["q"])
                return Reply({"messages": [{"id": str(i)} for i in range(len(INBOX))]})
            sender, results, company, code = INBOX[int(url.rsplit("/", 1)[1])]
            body = base64.urlsafe_b64encode(f"Your security code is: {code}".encode()).decode()
            return Reply({"internalDate": str(times[INBOX.index((sender, results, company, code))].timestamp() * 1000),
                          "snippet": "", "payload": {"body": {"data": body}, "headers": [
                              {"name": "Authentication-Results", "value": results},
                              {"name": "Authentication-Results", "value": auth(MAIL)},     # the forger's own
                              {"name": "From", "value": sender}, {"name": "Subject", "value": SUBJECT.format(company)}]}})
        monkeypatch.setattr(email_verify.httpx, "get", get)
        f._access_token = lambda: "t"
        f.method, f.get = (lambda: "gmail_api"), f._candidates_gmail
        return f

    class Imap:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def login(self, *a): pass
        def select(self, *a, **k): pass

        def search(self, charset, *query):
            f.asked.append(" ".join(query))
            return "OK", [b" ".join(str(i).encode() for i in reversed(range(len(INBOX))))]

        def fetch(self, mid, what):
            sender, results, company, code = INBOX[int(mid)]
            m = EmailMessage()
            m["Authentication-Results"] = " ".join(results.split())
            m["From"], m["Subject"], m["Date"] = sender, SUBJECT.format(company), times[int(mid)]
            m.set_content(f"Your security code is: {code}")
            raw = m.as_bytes().replace(b"\nFrom:", f"\nAuthentication-Results: {' '.join(auth(MAIL).split())}\nFrom:".encode(), 1)
            return "OK", [(b"", raw)]
    monkeypatch.setattr(email_verify.imaplib, "IMAP4_SSL", Imap)
    f.cfg = type("C", (), {"gmail_user": "u", "gmail_app_password": "p"})
    f.method, f.get = (lambda: "imap"), f._candidates_imap
    return f


def test_only_the_real_code_for_this_company_is_fresh(inbox):
    assert inbox.fetch_candidates(NOW, company="acme", timeout_s=0) == ["RIGHTX44", "OTHERX33"]
    assert inbox.get(NOW, "acme", 6, fresh_only=True) == ["RIGHTX44"]


def test_a_flood_from_strangers_cannot_push_the_real_mail_out(inbox):
    """Only a few mails are read, so the search itself must ask for Greenhouse's."""
    inbox.get(NOW, "acme", 6)
    assert inbox.asked and all("from:(greenhouse-mail.io OR " in q for q in inbox.asked)


def test_giant_headers_cannot_stall_the_lookup():
    import time
    t = time.time()
    for giant in ('"\\' * 50_000, "; dmarc=pass " * 20_000):
        assert not _is_code_email(f"no-reply@{MAIL}", SUBJECT.format("Acme"), "mx.google.com;" + giant)
    assert not _company_in_subject("acme", "x " * 20_000)
    assert time.time() - t < 1
