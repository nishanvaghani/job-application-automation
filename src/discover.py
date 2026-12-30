"""Discover Greenhouse jobs by scanning company boards via the public Job Board API.

Greenhouse has no global search, so we iterate the board tokens in
config/company_boards.txt and filter each board's jobs by your keywords.

Public API (no auth). The list endpoint already carries `first_published`
(the listing time, used for freshness priority) and `company_name`:
  GET https://boards-api.greenhouse.io/v1/boards/<token>/jobs?content=true
"""
from __future__ import annotations

import html
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

API = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"

BOARD_WORKERS = 32        # parallel board/job downloads
DETAIL_FETCH_CAP = 150    # max per-job description downloads per pass (newest first)
DESC_SCAN_MAX_AGE_H = 168  # description-search horizon (1wk) when no freshness cap is set
FETCH_TIMEOUT = 12        # per-board/job HTTP timeout — a slow/dead board can't drag the scan


@dataclass
class Job:
    company: str                      # board token, e.g. "stripe"
    job_id: str
    title: str
    location: str
    url: str                          # absolute_url -> the application page
    description: str = ""
    company_name: str = ""            # display name from API, e.g. "Stripe"
    posted_at: datetime | None = None  # first_published — used for freshness priority
    updated_at: datetime | None = None
    apply_url: str = ""               # canonical ATS-hosted application form
    ats: str = "greenhouse"           # greenhouse | lever | ashby — picks the filler
    source: str = "boards"            # boards | mygreenhouse — where the job was found

    @property
    def key(self) -> str:
        return f"{self.ats}:{self.company}:{self.job_id}" if self.ats != "greenhouse" \
            else f"{self.company}:{self.job_id}"

    @property
    def form_url(self) -> str:
        """The page to actually fill — the canonical ATS-hosted application form."""
        return self.apply_url or self.url


def _strip_html(raw: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", raw or "")).strip()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)  # handles "2026-06-02T11:35:23-04:00"
    except (ValueError, TypeError):
        return None


# US / remote signals (substring, multi-char & safe — no bare 2-letter codes that
# collide with words like "in"=Indiana inside "Bengaluru").
_US_STATES = ("alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho", "illinois",
    "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine", "maryland",
    "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana",
    "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah",
    "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming")
_US_CITIES = ("san francisco", "new york", "los angeles", "chicago", "seattle",
    "austin", "boston", "denver", "atlanta", "miami", "dallas", "houston",
    "philadelphia", "san diego", "portland", "nashville", "charlotte", "phoenix",
    "minneapolis", "detroit", "san jose", "washington, d.c", "washington dc",
    "salt lake city", "raleigh", "pittsburgh", "columbus", "tampa", "orlando",
    "sacramento", "san antonio", "kansas city", "st. louis", "cincinnati",
    "menlo park", "mountain view", "palo alto", "santa monica", "brooklyn",
    "oakland", "irvine", "bellevue", "redmond", "richardson")
_US_SIGNALS = ("remote", "united states", "usa", "u.s.", "u.s ", "u.s,", "america",
    "anywhere", "nationwide", "hybrid", "wfh", "us-", "us remote", "remote us",
    "nyc", "sfo", "sfbay", "bay area", "atx", "pdx", "dfw", "lax", " chi", "chi,",
    " sea", "sea,", " sf", "sf,", " bos", "bos,") + _US_STATES + _US_CITIES
# Clearly-foreign markers -> drop (this search is for US jobs).
_FOREIGN = ("india", "bengaluru", "bangalore", "mumbai", "delhi", "hyderabad", "pune",
    "chennai", "gurgaon", "noida", "london", "dublin", "ireland", "united kingdom",
    " uk", "uk)", "u.k", "england", "scotland", "manchester", "canada", "toronto",
    "vancouver", "montreal", "ottawa", "calgary", "paris", "france", "germany",
    "berlin", "munich", "amsterdam", "netherlands", "spain", "madrid", "barcelona",
    "italy", "milan", "poland", "warsaw", "krakow", "portugal", "lisbon", "sweden",
    "stockholm", "singapore", "australia", "sydney", "melbourne", "tokyo", "japan",
    "china", "shanghai", "beijing", "hong kong", "korea", "seoul", "brazil",
    "sao paulo", "mexico city", "bogota", "buenos aires", "tel aviv", "israel",
    "dubai", "emea", "apac", "latam", "philippines", "manila", "vietnam", "hanoi",
    "indonesia", "jakarta", "switzerland", "zurich", "belgium", "brussels",
    "denmark", "copenhagen", "norway", "oslo", "finland", "helsinki", "austria",
    "vienna", "romania", "bucharest", "czech", "prague", "new zealand", "auckland",
    "south africa", "nigeria", "kenya", "egypt", "cairo", "colombia", "argentina")


# All 50 states + DC/PR (full names are unambiguous US signals).
_US_STATES = ("alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho", "illinois",
    "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine", "maryland",
    "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana",
    "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah",
    "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia", "puerto rico")
# 2-letter codes matched ONLY as ", xx" + a WORD BOUNDARY, so ", ca" hits
# "Dallas, CA" but NOT "Toronto, Canada", and ", in"/", me" don't catch India/Mexico.
_US_ABBR_RE = re.compile(r",\s*(" + "|".join((
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id", "il", "in",
    "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv",
    "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn",
    "tx", "ut", "vt", "va", "wa", "wv", "wi", "wy", "dc", "pr")) + r")\b")
_US_STRONG = ("united states", "u.s.a", " usa", "usa,", " u.s.", " us,", ", us", " us ",
    "(us)", "remote us", "us remote", "remote - us", "remote-us", "us only")
# Extend the foreign list with countries / regions / unambiguously-foreign cities.
_FOREIGN = _FOREIGN + (
    # "Georgia" alone is ambiguous (US state vs. the country) and stays in
    # _US_STATES for that reason — disambiguate via the country's capital
    # instead, so "Tbilisi, Georgia" doesn't slip past as a US state match.
    "tbilisi",
    "canada", "ontario", "quebec", "toronto", "montreal", "ottawa", "calgary",
    "vancouver", "edmonton", "winnipeg", "mexico", "guadalajara", "monterrey",
    "brazil", "brasil", "são paulo", "sao paulo", "argentina", "buenos aires",
    "colombia", "bogota", "bogotá", "chile", "santiago", "peru", "lima", "costa rica",
    "england", "scotland", "wales", "manchester", "edinburgh", "glasgow", "france",
    "paris", "lyon", "germany", "berlin", "munich", "münchen", "frankfurt", "hamburg",
    "spain", "madrid", "barcelona", "portugal", "lisbon", "lisboa", "porto", "italy",
    "rome", "milan", "milano", "netherlands", "amsterdam", "rotterdam", "belgium",
    "brussels", "switzerland", "zurich", "zürich", "geneva", "austria", "vienna",
    "poland", "warsaw", "krakow", "kraków", "czech", "prague", "romania", "bucharest",
    "hungary", "budapest", "greece", "athens", "sweden", "stockholm", "norway", "oslo",
    "denmark", "copenhagen", "finland", "helsinki", "estonia", "turkey", "istanbul",
    "israel", "tel aviv", "jerusalem", "uae", "united arab emirates", "dubai",
    "abu dhabi", "saudi", "riyadh", "qatar", "doha", "egypt", "cairo", "nigeria",
    "lagos", "kenya", "nairobi", "south africa", "johannesburg", "cape town", "japan",
    "tokyo", "osaka", "south korea", "seoul", "china", "beijing", "shanghai", "shenzhen",
    "guangzhou", "hong kong", "taiwan", "taipei", "singapore", "thailand", "bangkok",
    "vietnam", "hanoi", "ho chi minh", "philippines", "manila", "indonesia", "jakarta",
    "malaysia", "kuala lumpur", "australia", "sydney", "melbourne", "brisbane", "perth",
    "new zealand", "auckland", "pakistan", "karachi", "lahore", "bangladesh", "dhaka",
    "sri lanka", "colombo", "kolkata", "ahmedabad", "gurugram", "emea", "apac", "latam",
    "(uk", "u.k.", "europe", "asia pacific")


def _load_us_cities() -> frozenset:
    """~15k US city/town names (GeoNames cities≥500, bundled config/us_cities.txt)."""
    try:
        from pathlib import Path
        p = Path(__file__).resolve().parent.parent / "config" / "us_cities.txt"
        return frozenset(x.strip() for x in p.read_text(encoding="utf-8").splitlines() if x.strip())
    except Exception:  # noqa: BLE001
        return frozenset()


_US_CITIES = _load_us_cities()

# --- "is this job clearly outside the US?" (stricter to say yes than _location_ok
# is to say no: a place nobody recognises, "HQ" or "Woburn MA", is NOT foreign) ---
_NAMES_US_RE = re.compile(r"\b(?:u\.?s\.?a?|united states|north america|nationwide)(?![a-z])")
_US_STATE_RE = re.compile(r"\b(?:" + "|".join(_US_STATES) + r")\b")
# Large US cities that say "US" even beside a foreign one ("Bengaluru / San Francisco").
_BIG_US_CITY_RE = re.compile(
    r"\b(?:san francisco|new york|nyc|los angeles|chicago|seattle|austin|boston|denver|atlanta|miami|"
    r"dallas|houston|philadelphia|san diego|nashville|phoenix|minneapolis|detroit|raleigh|pittsburgh|"
    r"palo alto|mountain view|menlo park|bay area)\b")
_FOREIGN_NAMES = {re.sub(r"[^\w. ]", "", f).strip() for f in _FOREIGN} | {
    "ukraine", "kyiv", "serbia", "belgrade", "bulgaria", "sofia", "croatia", "zagreb", "slovakia",
    "slovenia", "lithuania", "vilnius", "latvia", "riga", "luxembourg", "iceland", "cyprus", "malta",
    "morocco", "tunisia", "ghana", "ecuador", "uruguay", "guatemala", "armenia", "kazakhstan", "nepal",
    "new delhi", "mississauga", "british columbia", "alberta", "saskatchewan", "manitoba", "nova scotia"}
_FOREIGN_RE = re.compile(r"(?<![a-z])(?:" + "|".join(
    re.escape(f) for f in sorted(_FOREIGN_NAMES, key=len, reverse=True)) + r")(?![a-z])")
_FOREIGN_CODE_RE = re.compile(r",\s*(?:on|bc|ab|qc|nz|uk)\b")      # Canadian provinces etc.: not US state codes
# Country codes that are also state codes: "Bengaluru, IN" is India, not Indiana.
_CODE_CLASH_RE = re.compile(
    r"\b(?:bengaluru|bangalore|mumbai|delhi|hyderabad|pune|chennai|gurgaon|gurugram|noida|kolkata|ahmedabad)\b.*,\s*in\b"
    r"|\b(?:toronto|montreal|calgary|edmonton|winnipeg|mississauga|vancouver)\b.*,\s*ca\b"
    r"|\b(?:berlin|munich|münchen|frankfurt|hamburg)\b.*,\s*de\b|\b(?:tel aviv|jerusalem)\b.*,\s*il\b"
    r"|\bbogot[aá]\b.*,\s*co\b|\bbuenos aires\b.*,\s*ar\b|\bjakarta\b.*,\s*id\b")


def names_us(loc: str) -> bool:
    """The location says it includes the US: by name, a state, ", ST" or a large city."""
    l = (loc or "").lower()
    if _NAMES_US_RE.search(l) or _BIG_US_CITY_RE.search(l):
        return True
    if "tbilisi" in l or _CODE_CLASH_RE.search(l):
        return False
    return bool(_US_STATE_RE.search(l.replace("baja california", "")) or _US_ABBR_RE.search(l))


def clearly_foreign(loc: str) -> bool:
    """The location names a place outside the US and nothing in the US."""
    l = (loc or "").lower()
    # "Perth Amboy" and "Indian Wells" are US towns, though "Perth" alone is not.
    named = ",".join(p for p in re.split(r"[,;/|()]", l)
                     if p.strip() in _FOREIGN_NAMES or p.strip() not in _US_CITIES)
    return bool(_FOREIGN_RE.search(named) or _FOREIGN_CODE_RE.search(l)) and not names_us(l)


def _us_city_only(l: str) -> bool:
    """A comma/slash part of the location is a known US city, so a US 'Dallas' /
    'Greater Austin Area' city-only listing is kept without needing a state."""
    if not _US_CITIES:
        return False
    for part in re.split(r"[,/|()]", l):
        p = re.sub(r"\s+(area|region|metro|metropolitan|city|county|usa)$", "",
                   re.sub(r"^(greater|the|metro|metropolitan|near|in)\s+", "", part.strip()))
        if len(p) >= 4 and p in _US_CITIES:
            return True
    return False


def _location_ok(loc: str, extra_allow: list[str]) -> bool:
    """US-or-remote roles pass; clearly-foreign-only roles are dropped; unknown
    (city-only / state-only US) locations are kept. A US signal — "United States",
    a state name, or a ", ST" code — always wins, so a US city is never dropped just
    because it shares a name with a foreign one."""
    l = (loc or "").lower().strip()
    if not l:
        return True
    # 1) explicit US (United States / a state name / a ", ST" code) wins outright.
    if (any(s in l for s in _US_STRONG) or any(s in l for s in _US_STATES)
            or _US_ABBR_RE.search(l)):
        return True
    # 2) explicit foreign country / region / city → drop (before weak signals, so
    #    "Remote - EMEA" is dropped even though it says "remote").
    if any(f in l for f in _FOREIGN):
        return False
    # 3) remote/hybrid, a recognized US city (~15k bundled), or the user's list → keep.
    if (any(s in l for s in _US_SIGNALS) or any(a in l for a in extra_allow)
            or _us_city_only(l)):
        return True
    # 4) a place we don't recognize as a US city and that isn't flagged foreign →
    #    treat as non-US and drop (the bundled US-cities list verifies city-only).
    return False


def _passes_basic(job: Job, disc: dict) -> bool:
    """Location + exclude filters — the cheap checks that need no description."""
    title = job.title.lower()
    excludes = [x.lower() for x in disc.get("title_excludes", []) if x]
    if excludes and any(x in title for x in excludes):
        return False
    locations = [l.lower() for l in disc.get("locations", []) if l]
    if locations and not _location_ok(job.location, locations):
        return False
    return True


def _title_hit(job: Job, disc: dict) -> bool:
    title = job.title.lower()
    title_kw = [k.lower() for k in disc.get("title_keywords", []) if k]
    return bool(title_kw) and any(k in title for k in title_kw)


def _desc_hit(job: Job, disc: dict) -> bool:
    # Description match uses MORE SPECIFIC software-engineering phrases so we
    # don't sweep in every sales/support role that merely mentions "software".
    desc = job.description.lower()
    desc_kw = [k.lower() for k in disc.get("description_keywords", []) if k]
    return bool(desc_kw) and any(k in desc for k in desc_kw)


def fetch_board(client: httpx.Client, token: str, content: bool = False) -> list[Job]:
    """List a board's jobs. content=False is ~50x lighter (no descriptions) —
    descriptions are fetched per-job afterwards, only where needed."""
    url = API.format(token=token)
    try:
        resp = client.get(url, params={"content": "true"} if content else None,
                          timeout=FETCH_TIMEOUT)
        resp.raise_for_status()
    except Exception:  # noqa: BLE001 — dead/unreachable board, skip silently
        return []

    jobs = []
    for j in resp.json().get("jobs", []):
        jobs.append(
            Job(
                company=token,
                job_id=str(j.get("id")),
                title=j.get("title", "").strip(),
                location=((j.get("location") or {}).get("name") or "").strip(),
                url=j.get("absolute_url", "").strip(),
                description=_strip_html(j.get("content", "")),
                company_name=(j.get("company_name") or token).strip(),
                posted_at=_parse_dt(j.get("first_published")),
                updated_at=_parse_dt(j.get("updated_at")),
                apply_url=f"https://job-boards.greenhouse.io/{token}/jobs/{j.get('id')}",
            )
        )
    return jobs


def fetch_job(token: str, job_id: str) -> Job | None:
    """Fetch one job's full detail (title, location, description) by token + id."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job_id}"
    try:
        with httpx.Client(headers={"User-Agent": "Mozilla/5.0 (autojob)"}) as client:
            resp = client.get(url, timeout=FETCH_TIMEOUT)
            resp.raise_for_status()
            j = resp.json()
    except Exception:  # noqa: BLE001 — single job's detail fetch failed, skip silently
        return None
    return Job(
        company=token,
        job_id=str(j.get("id", job_id)),
        title=j.get("title", "").strip(),
        location=((j.get("location") or {}).get("name") or "").strip(),
        url=j.get("absolute_url", "").strip(),
        description=_strip_html(j.get("content", "")),
        company_name=(j.get("company_name") or token).strip(),
        posted_at=_parse_dt(j.get("first_published")),
        updated_at=_parse_dt(j.get("updated_at")),
        apply_url=f"https://job-boards.greenhouse.io/{token}/jobs/{j.get('id', job_id)}",
    )


def _aware(dt):
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def effective_dt(job: Job, use_updated: bool = True):
    """The date a listing should be judged 'fresh' by. Job sites show when a
    listing was last refreshed/reposted, so we use the MORE RECENT of
    first_published and updated_at — a months-old role that the company
    refreshes today counts as fresh today. use_updated=False -> original date."""
    p = _aware(job.posted_at)
    u = _aware(getattr(job, "updated_at", None)) if use_updated else None
    if p and u:
        return max(p, u)
    return u or p


def age_hours(job: Job, use_updated: bool = True) -> float:
    dt = effective_dt(job, use_updated)
    if dt is None:
        return float("inf")
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


def _age_h(job: Job) -> float:
    return age_hours(job)


def discover(boards: list[str], discovery_cfg: dict,
             max_age_hours: float | None = None) -> list[Job]:
    """Scan all boards in parallel (light listings), then download descriptions
    only for jobs that might match on description — newest first, capped."""
    with httpx.Client(headers={"User-Agent": "Mozilla/5.0 (autojob)"}) as client:
        with ThreadPoolExecutor(max_workers=BOARD_WORKERS) as pool:
            per_board = list(pool.map(lambda t: fetch_board(client, t), boards))

    matched: list[Job] = []
    desc_candidates: list[Job] = []
    search_desc = bool(discovery_cfg.get("search_in_description", False))
    desc_horizon = max_age_hours or DESC_SCAN_MAX_AGE_H
    for job in (j for jobs in per_board for j in jobs):
        if not job.url or not _passes_basic(job, discovery_cfg):
            continue
        if _title_hit(job, discovery_cfg):
            matched.append(job)
        elif search_desc and _age_h(job) <= desc_horizon:
            desc_candidates.append(job)

    # Per-job description downloads: only recent non-title matches, newest first.
    desc_candidates.sort(key=_age_h)
    if len(desc_candidates) > DETAIL_FETCH_CAP:
        print(f"  (description-scan capped at {DETAIL_FETCH_CAP} newest of "
              f"{len(desc_candidates)} candidates ≤{desc_horizon:g}h old)")
        desc_candidates = desc_candidates[:DETAIL_FETCH_CAP]
    if desc_candidates:
        with ThreadPoolExecutor(max_workers=BOARD_WORKERS) as pool:
            details = list(pool.map(
                lambda j: fetch_job(j.company, j.job_id), desc_candidates))
        matched.extend(d for d in details if d and _desc_hit(d, discovery_cfg))
    return matched


# ===================================================================== Lever
LEVER_API = "https://api.lever.co/v0/postings/{token}"


def _lever_job(token: str, p: dict) -> Job:
    cats = p.get("categories") or {}
    created = p.get("createdAt")
    posted = (datetime.fromtimestamp(created / 1000, tz=timezone.utc)
              if isinstance(created, (int, float)) else None)
    return Job(
        company=token, job_id=str(p.get("id")), title=(p.get("text") or "").strip(),
        location=(cats.get("location") or "").strip(),
        url=p.get("hostedUrl", ""),
        description=p.get("descriptionPlain") or p.get("descriptionBodyPlain") or "",
        company_name=token.replace("-", " ").title(), posted_at=posted,
        apply_url=p.get("applyUrl") or (p.get("hostedUrl", "") + "/apply"),
        ats="lever",
    )


def fetch_posting(ats: str, token: str, job_id: str) -> Job | None:
    """One Lever/Ashby posting by id (its real title), or None if it can't be read."""
    try:
        with httpx.Client() as client:
            if ats == "ashby":          # no per-posting endpoint: look it up on the board
                return next((j for j in fetch_ashby_board(client, token) if j.job_id == job_id), None)
            resp = client.get(f"{LEVER_API.format(token=token)}/{job_id}",
                              params={"mode": "json"}, timeout=FETCH_TIMEOUT)
            resp.raise_for_status()
            return _lever_job(token, resp.json())
    except Exception:  # noqa: BLE001 — gone or offline: the caller has a fallback
        return None


def fetch_lever_board(client: httpx.Client, token: str) -> list[Job]:
    try:
        resp = client.get(LEVER_API.format(token=token), params={"mode": "json"}, timeout=FETCH_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception:  # noqa: BLE001 — dead/unreachable board, skip silently
        return []
    return [_lever_job(token, p) for p in (data if isinstance(data, list) else [])]


# ===================================================================== Ashby
ASHBY_API = "https://api.ashbyhq.com/posting-api/job-board/{token}"


def fetch_ashby_board(client: httpx.Client, token: str) -> list[Job]:
    try:
        resp = client.get(ASHBY_API.format(token=token),
                          params={"includeCompensation": "true"}, timeout=FETCH_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception:  # noqa: BLE001 — dead/unreachable board, skip silently
        return []
    name = (data.get("name") or token).strip() if isinstance(data, dict) else token
    jobs = []
    for j in (data.get("jobs", []) if isinstance(data, dict) else []):
        if not j.get("isListed", True):
            continue
        jobs.append(Job(
            company=token, job_id=str(j.get("id")), title=(j.get("title") or "").strip(),
            location=(j.get("location") or "").strip(),
            url=j.get("jobUrl", ""), description=j.get("descriptionPlain") or "",
            company_name=name, posted_at=_parse_dt(j.get("publishedAt")),
            apply_url=(j.get("jobUrl", "") + "/application"), ats="ashby",
        ))
    return jobs


def _discover_simple(boards: list[str], discovery_cfg: dict, fetch_fn) -> list[Job]:
    """Lever/Ashby return full descriptions in the list call, so one parallel
    fetch per board + filter (no per-job description downloads needed)."""
    if not boards:
        return []
    with httpx.Client(headers={"User-Agent": "Mozilla/5.0 (autojob)"}) as client:
        with ThreadPoolExecutor(max_workers=BOARD_WORKERS) as pool:
            per_board = list(pool.map(lambda t: fetch_fn(client, t), boards))
    search_desc = bool(discovery_cfg.get("search_in_description", False))
    out = []
    for job in (j for jobs in per_board for j in jobs):
        if not job.url or not _passes_basic(job, discovery_cfg):
            continue
        if _title_hit(job, discovery_cfg) or (search_desc and _desc_hit(job, discovery_cfg)):
            out.append(job)
    return out


# Defense / aerospace companies that require U.S. citizenship or a security
# clearance (ITAR/EAR) — skipped when discovery.exclude_defense is on.
# Edit config/defense_boards.txt to add/remove; this is the built-in baseline.
DEFENSE_BOARDS = {
    "anduril", "andurilindustries", "spacex", "shieldai", "shield-ai", "saronic",
    "vannevar", "vannevarlabs", "relativity", "relativityspace", "rocketlab",
    "rocketlabusa", "rocketlabnational", "planet", "planetlabs", "axiomspace",
    "maxar", "redwire", "sierraspace", "sierranevada", "snc", "loftorbital",
    "loft-orbital", "trueanomaly", "true-anomaly", "apex", "apexspace", "muon",
    "muonspace", "capella", "capellaspace", "stokespace", "stoke-space", "ursamajor",
    "ursamajortech", "ursa-major", "venusaerospace", "venus-aerospace", "epirus",
    "hadrian", "palantir", "palantirtechnologies", "lockheed", "lockheedmartin",
    "northrop", "northropgrumman", "raytheon", "rtx", "boeing", "generaldynamics",
    "l3harris", "baesystems", "bae", "leidos", "saic", "boozallen", "boozallenhamilton",
    "caci", "mantech", "peraton", "parsons", "v2x", "vectrus", "qinetiq",
    "mercurysystems", "aerovironment", "skydio", "helsing", "castelion",
    "chaosindustries", "machindustries", "firefly", "fireflyspace", "kratos",
}
# Title signals that a role itself requires citizenship/clearance (catches
# defense roles at companies NOT in the blocklist). Title-only — description
# export-control boilerplate is too common to filter on.
DEFENSE_TITLE = ("itar", "ts/sci", "security clearance", "active clearance",
                 "secret clearance", "top secret", "polygraph", "u.s. citizen",
                 "us citizen required", "must be a u.s. citizen", "u.s. person",
                 "clearance required", "cleared ", "ts clearance")


def _is_defense(job: Job) -> bool:
    if job.company.lower() in DEFENSE_BOARDS:
        return True
    t = (job.title or "").lower()
    return any(s in t for s in DEFENSE_TITLE)


def discover_all(cfg, max_age_hours: float | None = None) -> list[Job]:
    """Discover across every configured ATS: Greenhouse + Lever + Ashby.
    Skips defense/aerospace companies (US-citizenship/clearance required) unless
    discovery.exclude_defense is false."""
    disc = cfg.settings.get("discovery", {})
    exclude_def = disc.get("exclude_defense", True)
    extra = {b.lower() for b in (disc.get("defense_boards_extra") or [])}
    blocked = (DEFENSE_BOARDS | extra) if exclude_def else set()

    def keep(tokens):
        return [t for t in tokens if t.lower() not in blocked]

    jobs = discover(keep(cfg.boards), disc, max_age_hours=max_age_hours)
    jobs += _discover_simple(keep(cfg.lever_boards), disc, fetch_lever_board)
    jobs += _discover_simple(keep(cfg.ashby_boards), disc, fetch_ashby_board)
    if exclude_def:
        before = len(jobs)
        jobs = [j for j in jobs if not _is_defense(j)]
        if before - len(jobs):
            print(f"  (skipped {before - len(jobs)} defense/clearance-required role(s))")
    return jobs
