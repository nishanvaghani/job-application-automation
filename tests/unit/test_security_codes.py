"""Security codes: the CFD Research case (a code starting with "20" was thrown away
as a date, then six codes for other companies were typed in)."""
from datetime import datetime, timezone

import pytest

from src.email_verify import EmailCodeFetcher, extract_code

BODY = ("Copy and paste this code into the security code field on your application: {} "
        "After you enter the code, resubmit your application. © 2026 Greenhouse 18 West 18th Street")


@pytest.mark.parametrize("code", ["20662582", "20261229", "20000000", "06479708", "iyDfZNOR"])
def test_every_code_in_a_greenhouse_email_is_read(code):
    assert extract_code(BODY.format(code)) == code


def test_a_date_is_not_a_code():
    assert extract_code("Interview on 20261229 at noon") is None


def test_the_code_wins_over_a_date_near_it():
    assert extract_code("Security code requested 20261229. " + BODY.format("20662582")) == "20662582"


OWN, OLD_OWN = (3000, "OWN11111", True, True), (1000, "OLD22222", True, False)
OTHER = (4000, "OTH33333", False, True)


def fetcher(monkeypatch, *answers):
    f = EmailCodeFetcher.__new__(EmailCodeFetcher)
    clock, calls = [0.0], []

    def rows(*a, fresh_only=False, **k):
        calls.append(fresh_only)
        return f._rank(answers[min(len(calls), len(answers)) - 1], 6, fresh_only)
    monkeypatch.setattr(f, "method", lambda: "gmail_api", raising=False)
    monkeypatch.setattr(f, "_candidates_gmail", rows, raising=False)
    monkeypatch.setattr("src.email_verify.time.time", lambda: clock[0])
    monkeypatch.setattr("src.email_verify.time.sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    f.calls = calls
    return f


NOW = datetime.now(timezone.utc)


def test_waits_for_its_own_code_instead_of_trying_other_companies(monkeypatch):
    f = fetcher(monkeypatch, [OTHER], [OTHER, OLD_OWN], [OTHER, OLD_OWN, OWN])
    assert f.fetch_candidates(NOW, company="CFD", timeout_s=60)[0] == "OWN11111"


def test_falls_back_to_the_rest_only_when_its_own_never_comes(monkeypatch):
    f = fetcher(monkeypatch, [OTHER, OLD_OWN])
    assert f.fetch_candidates(NOW, company="CFD", timeout_s=60) == ["OLD22222", "OTH33333"]
    assert len(f.calls) > 5      # it did keep looking first
