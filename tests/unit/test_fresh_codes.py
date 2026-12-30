from datetime import datetime, timezone
from src.email_verify import EmailCodeFetcher

OLD, NEW, OTHER = (1000, "OLD11111", True, False), (3000, "NEW22222", True, True), (4000, "OTH33333", False, True)


def fetcher(monkeypatch, *answers):
    f = EmailCodeFetcher.__new__(EmailCodeFetcher)
    calls = iter(answers)
    monkeypatch.setattr(f, "method", lambda: "gmail_api", raising=False)
    monkeypatch.setattr(f, "_candidates_gmail", lambda *a, **k: f._rank(next(calls), 4, **{x: v for x, v in k.items()}), raising=False)
    monkeypatch.setattr("src.email_verify.time.sleep", lambda s: None)
    return f


def test_fresh_only_waits_for_the_new_code(monkeypatch):
    f = fetcher(monkeypatch, [OLD], [OLD, OTHER], [OLD, OTHER, NEW])
    assert f.fetch_candidates(datetime.now(timezone.utc), company="mygreenhouse", fresh_only=True) == ["NEW22222"]


def test_applications_still_get_every_candidate(monkeypatch):
    f = fetcher(monkeypatch, [OLD, OTHER, NEW])
    assert f.fetch_candidates(datetime.now(timezone.utc), company="acme") == ["NEW22222", "OLD11111", "OTH33333"]
