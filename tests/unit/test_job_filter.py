"""Jobs you can't get (clearance, citizens or "U.S. persons" only) are skipped."""
import json

import pytest

from src.discover import Job
from src.job_filter import JobFilter, post_reason, title_reason

REQUIRED = [
    "Must be a U.S. citizen.",
    "U.S. Citizenship is required for this role.",
    "US citizenship required; we do not offer visa sponsorship.",
    "<li>U.S. Citizen</li>",
    "Applicants must be U.S. persons.",
    "our policy is to only hire “U.S. persons” who are permitted to have access to our technology without an export license.",
    "Due to ITAR, candidates must be a US citizen or lawful permanent resident.",
    "TS/SCI Clearance with Active CI Polygraph",
    "Active Top Secret clearance required",
    "An active Secret security clearance is required.",
    "Must be able to obtain and maintain a Secret clearance.",
    "Current Top Secret clearance and SCI eligible",
    "GRVTY is seeking a Backend Developer with a TS/SCI + Poly clearance to join us.",
    "&lt;p&gt;&lt;strong&gt;Clearance:&lt;/strong&gt; Active TS/SCI&lt;/p&gt;",
    "<h3>Nice to have</h3><ul><li>Go</li></ul><h3>Requirements</h3><ul><li>Active Secret clearance</li></ul>",
    "U.S. person status required (ability to obtain and maintain a clearance preferred).",
    "Must be a U.S. Person as defined under U.S. export control regulations, as required for access to controlled technology.",
    "US citizens only, no H1B or OPT.",
    "<h3>Bonus</h3><ul><li>Go</li></ul><p>Security Clearance: Active TS/SCI</p>",
    "Must be a US-citizen.",
    "Must be an American citizen.",
    "USC only",
    "USC or GC only, no sponsorship",
    "Requires clearance",
    "This role requires a clearance.",
    "Active Secret required",
    "Citizenship: US required",
    "Must be U.S.\u200b citizen",
    "You must hold a current Poly clearance",
    "Ability to obtain an active Secret-level clearance to access IL5 environments.",
    "Clearance required.",
    "• Eligible to obtain a clearance",
]
FINE = [
    "Requires customs clearance knowledge.",
    "This role requires clearance of imported goods.",
    "Customs clearance required for every shipment.",
    "Our lab requires renal clearance data.",
    "USC graduates and UCLA graduates are welcome. A USC degree is required.",
    "We are secretive about our roadmap; active Secret Santa participation required.",
    "Clearance is a plus. Active Secret preferred.",
    "We are American and citizen developers are required to test.",
    "We do not discriminate on citizenship: US law requires it.",
    "Dual-clearance and launch authorization workflows are required.",
    "",
    "A security clearance is a plus.",
    "Preferred: active Secret clearance",
    "Ability to obtain a security clearance is preferred but not required.",
    "No security clearance required.",
    "U.S. citizenship is not required.",
    "<h3>Nice to have</h3><ul><li>Active TS/SCI clearance</li><li>U.S. citizen</li></ul>",
    "<p><strong>Preferred Qualifications</strong></p><ul><li>Top Secret clearance</li></ul>",
    "We hire without regard to race, religion, sex, citizenship or national origin.",
    "All applicants are considered regardless of U.S. citizenship status.",
    "Must be a U.S. citizen or otherwise authorized to work in the United States.",
    "You must be authorized to work in the U.S.",
    "Model drug clearance and absorption. Clearance of proteins is required.",
    "Build customs clearance software. Customs clearance experience required.",
    "You must be a U.S. citizen, green card holder, or be eligible to obtain the required authorizations from the U.S. Department of State.",
    "To conform to U.S. export rules, applicant must be a (i) U.S. citizen or national, (iii) Refugee under 8 U.S.C. § 1157, or (iv) Asylee "
    "under 8 U.S.C. § 1158, or be eligible to obtain the required authorizations from the U.S. Department of State.",
    "Should the position require, and we determine that a candidate's U.S. person status necessitates an export license, we will consider other roles.",
    "Employment is contingent on verifying “U.S. Person” status, obtaining any necessary license, or a license exception.",
    "This position is restricted to U.S. citizens and permanent residents unless and until any required licenses are obtained.",
    "Must either be a “U.S. person” as defined by 22 C.F.R. § 120.62 or otherwise eligible for a federally issued export control license.",
    "Please consult an advisor if you are unsure whether you are a “U.S. Person.”",
    "US Citizen / Greencard or EAD ONLY",
    "Some roles may require a security clearance.",
    "We serve U.S. citizens and need engineers who care.",
    "If you hold a security clearance, let us know.",
]


@pytest.mark.parametrize("text", REQUIRED)
def test_a_clear_requirement_is_found(text):
    assert post_reason(text)


@pytest.mark.parametrize("text", FINE)
def test_anything_less_than_a_requirement_is_not(text):
    assert post_reason(text) is None


def test_the_reason_quotes_the_post_briefly():
    r = post_reason("<p>We build things.</p><p>Must be a U.S. citizen.</p><p>Lunch.</p>")
    assert r == "Must be a U.S. citizen."
    assert len(post_reason("Must be a U.S. citizen " + "and kind " * 500)) <= 200


def test_giant_posts_are_read_quickly():
    import time
    t = time.time()
    for text in ("must be " * 100_000, "<" * 300_000, "clearance " * 80_000, "U.S. citizen or " * 50_000, "a" * 900_000, "&amp;" * 200_000):
        post_reason(text)
    assert time.time() - t < 4


@pytest.mark.parametrize("title", [
    "Software Engineer (TS/SCI Clearance Required)", "Staff Software Engineer (Cleared)", "Software Engineer (Boulder, CO) (Secret)",
    "Senior Platform Engineer-TS Required", "DoD MLOps Software Engineer", "Engineer - Top Secret", "Engineer, FS Poly", "Dev (US Citizen)"])
def test_titles_that_say_it(title):
    assert title_reason(title)


@pytest.mark.parametrize("title", ["Backend Engineer", "Software Engineer, Secrets Management", "Engineer (No Clearance Required)",
                                   "Staff Engineer, Personalization", "Dodge Dealer Software Engineer", ""])
def test_titles_that_do_not(title):
    assert title_reason(title) is None


# ------------------------------------------------------------------ the settings
def job(company="acme", title="Software Engineer", description="", name=""):
    return Job(company=company, job_id="1", title=title, location="", url="", description=description, company_name=name)


@pytest.fixture
def f(cfg):
    return JobFilter(cfg)


def test_built_in_and_settings_companies(cfg):
    cfg.settings["discovery"] = {"defense_boards_extra": ["vardaspace"]}
    f = JobFilter(cfg)
    assert "Rocket Lab" in f.reason(job("rocketlab", name="Rocket Lab")) and f.reason(job("VardaSpace"))
    assert f.reason(job("shield-ai")) and f.reason(job("shieldai"))
    assert f.reason(job("checkr")) is None


def test_block_and_unblock(cfg, f):
    assert f.block("Acme Robotics")
    assert f.reason(job("acme-robotics")) and f.reason(job("ar", name="Acme Robotics")) and not f.reason(job("acme"))
    assert JobFilter(cfg).reason(job("acmerobotics"))             # another process sees it
    assert f.unblock("acmerobotics") and not f.reason(job("acme-robotics"))
    assert f.unblock("rocketlab") and not f.reason(job("rocketlab"))
    assert f.block("Rocket Lab") and f.reason(job("rocketlab"))
    assert not f.block("  ") and not f.block("!!!") and not f.block("x" * 500) and not f.unblock("never heard of it")


def test_unblocked_company_is_still_checked_by_title_and_post(f):
    f.unblock("rocketlab")
    assert f.reason(job("rocketlab", "Engineer (TS/SCI)")) and f.reason(job("rocketlab", description="Must be a U.S. citizen."))


def test_switches(cfg, f):
    clear = job(description="Must be a U.S. citizen.")
    assert f.reason(clear)
    assert f.set("read", False) and not f.reason(clear) and f.reason(job("rocketlab"))
    assert f.set("on", False) and not f.reason(job("rocketlab")) and not JobFilter(cfg).on
    assert not f.set("nonsense", True)


def test_the_setting_file_can_switch_it_off(cfg):
    cfg.settings["discovery"] = {"exclude_defense": False}
    f = JobFilter(cfg)
    assert not f.reason(job("rocketlab"))
    assert f.set("on", True) and JobFilter(cfg).reason(job("rocketlab"))        # the page wins


def test_does_an_old_skip_still_hold(f):
    post = f.reason(job(description="Must be a U.S. citizen."))
    assert f.still_skips("acme", "Engineer", post)
    f.set("read", False)
    assert not f.still_skips("acme", "Engineer", post)
    blocked = f.reason(job("rocketlab"))
    assert f.still_skips("rocketlab", "Engineer", blocked)
    f.unblock("rocketlab")
    assert not f.still_skips("rocketlab", "Engineer", blocked)


@pytest.mark.parametrize("bad", ['{"on": "x", "read": 3, "blocked": "abc", "allowed": [1, {}]}', "[]", '{"blocked": [[1]]}', "{"])
def test_a_damaged_file_keeps_the_filter_on(cfg, bad):
    (cfg.root / "config" / "job_filter.json").write_text(bad)
    f = JobFilter(cfg)
    assert f.on and f.reason(job("rocketlab")) and not f.reason(job("acme"))
    f.block("acme")
    assert (cfg.root / "config" / "job_filter.json").exists()


def test_companies_for_the_page(f):
    f.block("Acme Robotics")
    f.unblock("anduril")
    names = {c["id"]: c for c in f.companies()}
    assert names["acmerobotics"] == {"id": "acmerobotics", "name": "Acme Robotics", "yours": True}
    assert not names["rocketlab"]["yours"] and "anduril" not in names
    assert json.loads((f.path).read_text())["blocked"] == ["Acme Robotics"]


# ------------------------------------------------------------ a damaged settings file
@pytest.mark.parametrize("damage", ["{broken", "", "[1]", "null", '{"blocked": {"a": 1}}', '{"blocked": [1]}', '{"on": "no", "blocked": []}'])
def test_your_companies_stay_blocked_when_the_file_is_damaged(cfg, f, damage):
    assert f.block("Acme Robotics") and f.unblock("rocketlab") and f.set("read", False)
    f.path.write_text(damage)
    for g in (f, JobFilter(cfg)):                                   # running, and after a restart
        assert g.reason(job("acme-robotics")) and not g.reason(job("rocketlab")) and not g.read
        assert g.damaged and not g.block("Zeta")
    assert f.path.read_text() == damage                              # yours to repair
    f.path.write_text('{"blocked": ["Zeta"]}')
    g = JobFilter(cfg)
    assert not g.damaged and g.reason(job("zeta")) and not g.reason(job("acme-robotics"))


def test_a_copy_that_cannot_be_written_or_read_is_no_obstacle(cfg, f):
    copy = f.path.with_name("job_filter.json.last-good")
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.mkdir()
    assert f.block("Acme") and JobFilter(cfg).reason(job("acme"))
    f.path.write_text("{broken")
    assert JobFilter(cfg).reason(job("rocketlab"))                   # the built-in list
