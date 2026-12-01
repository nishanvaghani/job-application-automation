"""Grow config/company_boards.txt automatically.

Greenhouse has NO global cross-company search or public board directory — a
scanner can only check boards it knows about. This module attacks that from
two sides:

1. CANDIDATES — a large bundled list of US companies likely hosted on
   Greenhouse (fintech, tech, trading, crypto, health, consumer…). Every token
   is VALIDATED live against the public board API; bad guesses just drop out.
2. Web harvest (best effort) — searches the public web for
   job-boards.greenhouse.io links and extracts new tokens. Skipped silently
   if the search engines block us.

Run:  python -m src.main --expand-boards
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import quote_plus

import httpx

API = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}

# --- token-enumeration sources ----------------------------------------------
# None of Greenhouse/Lever/Ashby has a global cross-company search, so we
# DISCOVER company tokens two keyless ways and let live validation prune:
#   1. Common Crawl CDX index — a free, public URL index. Bulk: tens of thousands.
#   2. A real browser running `site:` searches — fresh boards not yet in CC.
CC_COLLINFO = "https://index.commoncrawl.org/collinfo.json"
CC_HOSTS = {
    "greenhouse": ["boards.greenhouse.io", "job-boards.greenhouse.io"],
    "lever": ["jobs.lever.co"],
    "ashby": ["jobs.ashbyhq.com"],
}
# The company token is the first path segment (or the ?for= param for Greenhouse).
_GH_PATH_RE = re.compile(r"(?:job-)?boards\.greenhouse\.io/([a-z0-9][a-z0-9_-]*)", re.I)
_GH_FOR_RE = re.compile(r"[?&]for=([a-z0-9][a-z0-9_-]*)", re.I)
_LEVER_RE = re.compile(r"jobs\.lever\.co/([a-z0-9][a-z0-9_.-]*)", re.I)
_ASHBY_RE = re.compile(r"jobs\.ashbyhq\.com/([a-z0-9][a-z0-9_.-]*)", re.I)
# Path segments that are never a company token.
_SLUG_JUNK = {"embed", "jobs", "v1", "job_board", "job-boards", "boards", "api",
              "favicon", "robots", "sitemap", "application", "apply", "interview",
              "share", "_next", "static", "assets"}
# Software-engineering default search terms (overridden by settings.discovery.title_keywords).
DEFAULT_SEARCH_ROLES = ["software engineer", "full-stack developer", "backend engineer",
                        "software developer"]

# US companies plausibly on Greenhouse. Wrong guesses are filtered out by the
# live validation pass, so err on the side of including.
CANDIDATES = """
openai anthropic databricks datadog mongodb cloudflare twilio snowflakecomputing
dropbox figma notion airtable asana calendly retool postman grammarly duolingo
discord reddit pinterest lyft instacart doordashusa roblox riotgames unity3d
samsara sentry snyk hashicorp gitlab elastic confluent dbtlabsinc starburstdata
fivetran montecarlodata alation collibra sigmacomputing thoughtspot benchling
flexport project44 flockfreight shipbob stord scaleai
ramp plaid chime gusto carta betterment wealthfront sofi upgrade upstart avant
current varomoney dave oportun lendingclub prosper figure blend earnin brigit
albert acorns stashinvest public alpaca addepar arcesium enfusion
clearwateranalytics toast billcom avidxchange billtrust tipalti melio paddle
adyen checkoutcom rapyd payoneer remitly transferwise n26 monzo klarna ziphq
sezzle flywire marqeta affirm robinhood stripe brex mercury navan nerdwallet
krakenfx gemini circle ripple chainalysis fireblocks anchorage paxos alchemy
consensys uniswaplabs opensea ledger bitgo falconx grayscale digitalcurrencygroup
twosigma point72 akunacapital imc drweng wehrtyou fiveringsllc
squarepointcapital schonfeld balyasnyassetmanagementlp mlp bridgewater87
jumptrading optiverus flowtraders sig towerresearchcapital voleon pdtpartners
aqrcapitalmanagementllc mavensecurities xtxmarkets gtsx virtu
kkr thecarlylegroup tpg generalatlantic warburgpincus insightpartners a16z
sequoiacapital blackstonegroup apolloglobal aresmanagement oaktreecapital
hioscar oscarhealth devoted cloverhealth headway springhealth includedhealth
helloalma growtherapy ro cedar zocdoc tempus color omadahealth virtahealth
hingehealth mavenclinic carbonhealth kindbody galileo
opendoor compass betterdotcom divvyhomes roofstock pacaso
lemonadeinc hippo70 root ethoslife policygenius newfrontinsurance coalitioninc
nytimes voxmedia buzzfeed axios theatlantic substackinc patreon
warbyparker allbirds glossier awaytravel faire etsy whatnot goatgroup stockx
andurilindustries spacex shieldai rocketlabusa relativity planetlabs axiomspace
airbyte hextechnologies modeanalytics preset bilt billtrust avalara taxbit
gunderson axon verkada flock-safety flocksafety samsara wiz wizinc lacework
crowdstrike okta1 zscaler abnormalsecurity vanta drata secureframe
deel rippling justworks trinet zenefits lattice cultureamp bamboohr
checkr persona socure alloy sardine unit21 middesk
modernfi moderntreasury moderntreasuryhq increase column lithic privacy
highnote synctera treasuryprime sila stripe
""".split() + """
anduril applieddigital cohere huggingface mistralai perplexityai runwayml
characterai adeptailabs imbue together suno elevenlabs glean writer
harvey sierra decagon cresta moveworks gong outreach apollo clari
people-ai 6sense demandbase drift qualified chili-piper
amplitude mixpanel heap pendo fullstory contentsquare hotjar
segment rudderstack hightouch census mparabola workato tray
zapier make-hq n8n temporal inngest trigger windmill
vercel netlify render railway flyio supabase neon planetscale
cockroachlabs yugabyte timescale clickhouse imply materialize
weaviate pinecone qdrant chroma turbopuffer lancedb
anyscale modal-labs replicate baseten fireworksai lambdalabs coreweave
nebius crusoe vast together-ai groq cerebras sambanova
huntress arcticwolf expel reliaquest huntress-labs
1password dashlane bitwarden keeper-security tailscale teleport
cloudflare-workers fastly bunny stytch workos clerk frontegg descope
auth0 fusionauth supertokens kinde propelauth
twilio-segment sendbird stream pusher ably pubnub agora
courier knock onesignal customerio braze iterable klaviyo attentive
postscript yotpo gorgias kustomer gladly front intercom
zendesk freshworks helpscout dixa
ramp-financial brex-inc mercury-technologies rho meowtechnologies
relayfi novo bluevine fundbox pipe capchase clearco
deel-inc remote oysterhr velocityglobal multiplier papayaglobal
gusto-inc justworks-inc rippling-inc
flexport-inc shippo easypost shipbob-inc deliverr stord-inc
convoy uber-freight transfix loadsmart
samsara-inc motive keeptruckin nuro aurora waymo cruise zoox
tesla-motors rivian lucidmotors fisker
duolingo-inc coursera udemy masterclass skillshare outschool
chegg quizlet brilliant
notion-labs coda airtable-inc clickup monday asana-inc wrike smartsheet-inc
miro figjam excalidraw lucid-software
calendly-inc cron vimcal reclaim clockwise
loom-inc mmhmm grain fathom otterai fireflies
linear height shortcut zenhub
postman-inc insomnia hoppscotch readme stoplight kong-inc
muxinc cloudinary imgix bytescale uploadcare
algolia meilisearch typesense elastic-co
launchdarkly split optimizely statsig flagsmith
sentry-io rollbar bugsnag honeycomb lightstep chronosphere grafana
datadog-inc newrelic dynatrace sumologic logzio
pagerduty incidentio firehydrant blameless
github-inc gitlab-inc bitbucket sourcegraph
jetbrains replit codesandbox stackblitz gitpod coder
""".split()


# Companies on Lever (jobs.lever.co/<token>). Validated against the Lever API.
LEVER_CANDIDATES = """
spotify palantir matchgroup getlabs gopuff netflix plaid kandji mux nuro
leadiq wealthsimple kayak fanduel attentive brex benchling faire quora
eventbrite cloudbeds yelp twitch sigfig sofi chime affirm robinhood
cohere huggingface scaleai weights-and-biases tecton aurora cruise zoox
gusto rippling deel remote justworks lattice culture-amp checkr persona
plaidinc upstart oportun mercury rampinc brexinc bolt ramp betterment
wealthfront stash acorns m1finance public titan fundrise yieldstreet
masterworks alto carta angellist republic stocktwits webull moomoo
coinbase kraken gemini circle paxos anchorage fireblocks chainalysis
ledger consensys uniswap opensea blockchain ripple stellar algorand
mercurytechnologies moderntreasury unit lithic increase column
nala wise revolut monzo n26 starling curve gocardless
""".split()

# Companies on Ashby (jobs.ashbyhq.com/<token>). Validated against the Ashby API.
ASHBY_CANDIDATES = """
ramp notion linear runway posthog baseten cursor watershed supabase replit
hex mercury openstore clipboardhealth modallabs anthropic scale airtable
vercel together perplexityai elevenlabs cohere glean writer harvey sierra
decagon mintlify braintrust dust unify clay anysphere census hightouch
modal pinecone weaviate unstructured langchain llamaindex cresta abridge
openevidence ambience hippocratic-ai cohereai suno udio pika lumalabs
characterai inflection adept imbue magic codeium tabnine sourcegraph
warp raycast arc browhttps zed fig commandbar dopt knock liveblocks
retool airplane render railway fly flyio neon planetscale turso xata
clerk workos stytch propelauth kinde frontegg descope unkey
resend loops customerio knocklabs courier novu plain pylon
ashby greenhouse gem fountain rippling deel remote velocity oysterhr
mercor micro1 alpaca brexhq stytchauth vanta drata secureframe sprinto
turing andela toptal gitlab huntress snyk semgrep socketsecurity
modern-health spring-health headway grow-therapy alma cerebral
ramp-fin every-io tigergraph dbt-labs metabase preset lightdash
""".split()

LEVER_API = "https://api.lever.co/v0/postings/{token}"
ASHBY_API = "https://api.ashbyhq.com/posting-api/job-board/{token}"


def _check_token(token: str) -> tuple[str, str, int] | None:
    """Greenhouse: (token, company_name, n_jobs) when the board exists + has jobs."""
    try:
        with httpx.Client(headers=UA, timeout=15) as client:
            resp = client.get(API.format(token=token))
            if resp.status_code != 200:
                return None
            jobs = resp.json().get("jobs", [])
            if not jobs:
                return None
            return token, (jobs[0].get("company_name") or token).strip(), len(jobs)
    except Exception:  # noqa: BLE001
        return None


def _check_lever(token: str) -> tuple[str, str, int] | None:
    try:
        with httpx.Client(headers=UA, timeout=15) as client:
            r = client.get(LEVER_API.format(token=token), params={"mode": "json"})
            if r.status_code != 200:
                return None
            posts = r.json()
            if isinstance(posts, list) and posts:
                return token, token.replace("-", " ").title(), len(posts)
    except Exception:  # noqa: BLE001
        pass
    return None


def _check_ashby(token: str) -> tuple[str, str, int] | None:
    try:
        with httpx.Client(headers=UA, timeout=15) as client:
            r = client.get(ASHBY_API.format(token=token), params={"includeCompensation": "true"})
            if r.status_code != 200:
                return None
            d = r.json()
            jobs = d.get("jobs", []) if isinstance(d, dict) else []
            if jobs:
                return token, (d.get("name") or token).strip(), len(jobs)
    except Exception:  # noqa: BLE001
        pass
    return None


def validate_tokens(tokens: list[str], checker=_check_token, workers: int = 24):
    out = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(checker, t): t for t in tokens}
        for fut in as_completed(futs):
            r = fut.result()
            if r:
                out.append(r)
    return sorted(out)


def classify_token(token: str):
    """Probe a token against all 3 ATS APIs. Returns (ats, token, name, n_jobs)
    for the FIRST that has an active board with jobs, else None."""
    for ats, checker in (("greenhouse", _check_token), ("ashby", _check_ashby),
                         ("lever", _check_lever)):
        r = checker(token)
        if r:
            return (ats, *r)
    return None


def classify_tokens(tokens: list[str], workers: int = 32) -> dict[str, list]:
    """Validate many tokens across all 3 ATSes in parallel; group by ATS."""
    found: dict[str, list] = {"greenhouse": [], "lever": [], "ashby": []}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for r in pool.map(classify_token, tokens):
            if r:
                ats, token, name, n = r
                found[ats].append((token, name, n))
    for v in found.values():
        v.sort()
    return found


def harvest_web(queries: list[str] | None = None) -> set[str]:
    """Best-effort: scrape search engines for greenhouse board URLs."""
    queries = queries or [
        'site:job-boards.greenhouse.io "software engineer"',
        'site:job-boards.greenhouse.io "full-stack developer"',
        'site:boards.greenhouse.io "backend engineer"',
    ]
    found: set[str] = set()
    pat = re.compile(r"(?:job-)?boards\.greenhouse\.io/([a-z0-9]+)")
    for q in queries:
        for url in (
            f"https://html.duckduckgo.com/html/?q={httpx.QueryParams({'q': q})['q']}",
            f"https://www.bing.com/search?q={httpx.QueryParams({'q': q})['q']}&count=50",
        ):
            try:
                resp = httpx.get(url, headers=UA, timeout=15, follow_redirects=True)
                if resp.status_code == 200:
                    found |= {m.lower() for m in pat.findall(resp.text)}
            except Exception:  # noqa: BLE001
                continue
    return {t for t in found if t not in ("embed", "jobs", "v1")}


# ---------------------------------------------------------------- token sources
def _extract_slugs(ats: str, text: str) -> set[str]:
    """Pull candidate company tokens out of raw text (CDX urls or search HTML)."""
    found: set[str] = set()
    if ats == "greenhouse":
        found |= {m.lower() for m in _GH_PATH_RE.findall(text)}
        found |= {m.lower() for m in _GH_FOR_RE.findall(text)}
    elif ats == "lever":
        found |= {m.lower() for m in _LEVER_RE.findall(text)}
    elif ats == "ashby":
        found |= {m.lower() for m in _ASHBY_RE.findall(text)}
    return {t.strip(".-_") for t in found
            if t and t not in _SLUG_JUNK and not t.isdigit() and 1 < len(t) <= 60}


def _cc_latest_index() -> str | None:
    try:
        r = httpx.get(CC_COLLINFO, headers=UA, timeout=20)
        if r.status_code == 200 and r.json():
            return r.json()[0].get("cdx-api")
    except Exception:  # noqa: BLE001
        pass
    return None


def _cc_query(cdx_api: str, host: str, limit: int) -> set[str]:
    """Stream matched URLs for host/* from the CDX index; return distinct urls."""
    urls: set[str] = set()
    params = {"url": f"{host}/*", "output": "json", "fl": "url", "limit": str(limit)}
    try:
        with httpx.stream("GET", cdx_api, params=params, headers=UA,
                          timeout=120, follow_redirects=True) as r:
            if r.status_code != 200:
                return urls
            for line in r.iter_lines():
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    u = obj.get("url") if isinstance(obj, dict) else None
                except Exception:  # noqa: BLE001
                    u = line  # some CDX shards stream plain text
                if u:
                    urls.add(u)
    except Exception:  # noqa: BLE001
        pass
    return urls


def harvest_commoncrawl_all(limit_per_host: int = 8000) -> dict[str, set[str]]:
    """Enumerate company tokens for all 3 ATSes from the free, keyless Common
    Crawl CDX index. The bulk source — typically most of the new companies."""
    out: dict[str, set[str]] = {"greenhouse": set(), "lever": set(), "ashby": set()}
    cdx = _cc_latest_index()
    if not cdx:
        print("  (Common Crawl index unreachable — skipping)")
        return out
    for ats, hosts in CC_HOSTS.items():
        for host in hosts:
            for u in _cc_query(cdx, host, limit_per_host):
                out[ats] |= _extract_slugs(ats, u)
    return out


def _launch_search_browser(pw, channel: str, headless: bool):
    """Prefer the user's real Chrome (less bot-detected); fall back to Chromium."""
    if channel:
        try:
            return pw.chromium.launch(channel=channel, headless=headless)
        except Exception:  # noqa: BLE001
            pass
    try:
        return pw.chromium.launch(headless=headless)
    except Exception:  # noqa: BLE001
        return None


def _search_html(page, engine: str, query: str, max_pages: int) -> str:
    htmls: list[str] = []
    q = quote_plus(query)
    for p in range(max_pages):
        if engine == "duckduckgo":
            url = f"https://html.duckduckgo.com/html/?q={q}"
        else:  # bing
            url = f"https://www.bing.com/search?q={q}&count=30&first={p * 30 + 1}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1000)
            htmls.append(page.content())
        except Exception:  # noqa: BLE001
            break
        if engine == "duckduckgo":
            break  # DDG html endpoint isn't reliably paginable via GET
    return "\n".join(htmls)


def harvest_search(role_queries=None, headless: bool = True, channel: str = "chrome",
                   engine: str = "bing", max_pages: int = 2) -> dict[str, set[str]]:
    """Drive a REAL browser to run `site:` searches across the 3 ATSes and scrape
    company tokens from the result links — the freshness source (boards too new
    for Common Crawl). Degrades to empty silently if the browser is blocked."""
    out: dict[str, set[str]] = {"greenhouse": set(), "lever": set(), "ashby": set()}
    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001
        print("  (Playwright unavailable — skipping browser search)")
        return out
    roles = [r for r in (role_queries or DEFAULT_SEARCH_ROLES) if r][:5]
    dorks = {
        "greenhouse": ["site:job-boards.greenhouse.io {r}", "site:boards.greenhouse.io {r}"],
        "lever": ["site:jobs.lever.co {r}"],
        "ashby": ["site:jobs.ashbyhq.com {r}"],
    }
    try:
        with sync_playwright() as pw:
            browser = _launch_search_browser(pw, channel, headless)
            if browser is None:
                print("  (could not launch a browser — skipping search)")
                return out
            page = browser.new_page()
            try:
                for ats, templates in dorks.items():
                    for tmpl in templates:
                        for r in roles:
                            html = _search_html(page, engine, tmpl.format(r=r), max_pages)
                            out[ats] |= _extract_slugs(ats, html)
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001
        print(f"  (browser search failed: {type(exc).__name__}; continuing without it)")
    return out


# ------------------------------------------------------------ validate + append
ATS_FILES = {"greenhouse": "company_boards.txt", "lever": "lever_boards.txt",
             "ashby": "ashby_boards.txt"}
ATS_CHECKERS = {"greenhouse": _check_token, "lever": _check_lever, "ashby": _check_ashby}
ATS_LABEL = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby"}


def _existing_tokens(path: Path) -> set[str]:
    out: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            bare = line.split("#", 1)[0].strip().lower()
            if bare:
                out.add(bare)
    return out


def _dead_path(root: Path, ats: str) -> Path:
    return root / "config" / f".dead_{ats}.txt"


def _load_dead(root: Path, ats: str) -> set[str]:
    p = _dead_path(root, ats)
    if not p.exists():
        return set()
    return {l.strip().lower() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()}


def _save_dead(root: Path, ats: str, tokens: set[str]) -> None:
    if not tokens:
        return
    with _dead_path(root, ats).open("a", encoding="utf-8") as fh:
        for t in sorted(tokens):
            fh.write(t + "\n")


def _validate_and_append(root: Path, ats: str, candidates: set[str], max_new: int) -> int:
    """Validate NEW (not-yet-known, not-known-dead) candidates against the ATS API
    and append the survivors. Caches misses so re-runs don't re-probe them."""
    path = root / "config" / ATS_FILES[ats]
    skip = _existing_tokens(path) | _load_dead(root, ats) | _SLUG_JUNK | {"coinbase"}
    new = sorted(t for t in candidates if t and t not in skip)
    if not new:
        return 0
    deferred = 0
    if max_new and len(new) > max_new:
        deferred = len(new) - max_new
        new = new[:max_new]
    msg = f"  validating {len(new)} {ATS_LABEL[ats]} candidate(s)"
    if deferred:
        msg += f" ({deferred} more deferred — re-run to continue)"
    print(msg + "…")
    valid = validate_tokens(new, checker=ATS_CHECKERS[ats])
    _save_dead(root, ats, set(new) - {t for t, _, _ in valid})  # remember misses
    if not valid:
        return 0
    header = "" if path.exists() else f"# {ATS_LABEL[ats]} board tokens. One per line.\n"
    with path.open("a", encoding="utf-8") as fh:
        if header:
            fh.write(header)
        fh.write("\n# --- auto-validated by --expand-boards ---\n")
        for token, name, n in valid:
            fh.write(f"{token:<28}# {name} ({n} open jobs)\n")
    print(f"  ✅ {ATS_LABEL[ats]}: +{len(valid)} boards. e.g. "
          + ", ".join(t for t, _, _ in valid[:8]))
    return len(valid)


def expand_boards(root: Path, *, use_web: bool = False, use_commoncrawl: bool = True,
                  use_search: bool = False, headless: bool = False, channel: str = "chrome",
                  role_queries=None, cc_limit: int = 10000, max_new_per_ats: int = 600) -> int:
    """Discover company board tokens and append validated ones to config/*_boards.txt.

    Sources (all keyless):
      • Common Crawl CDX — the bulk source. Works for GREENHOUSE + ASHBY (live-
        verified). Does NOT work for Lever: jobs.lever.co blocks crawlers, so CC
        only ever has its robots.txt — Lever grows from its hardcoded seeds only.
      • Hardcoded candidate seeds (all 3 ATSes).
      • use_search: a real-browser site: search — BEST-EFFORT only; search engines
        commonly block automation (Google consent-walls, Bing hides organic
        results), so it often yields nothing headless. Off by default.

    Each candidate is validated live; survivors are appended. Re-run to keep
    harvesting — validated AND known-dead tokens are remembered between runs."""
    cand: dict[str, set[str]] = {
        ats: {t.strip().lower() for t in seeds if t.strip()}
        for ats, seeds in (("greenhouse", CANDIDATES), ("lever", LEVER_CANDIDATES),
                           ("ashby", ASHBY_CANDIDATES))
    }

    if use_commoncrawl:
        cc = harvest_commoncrawl_all(cc_limit)
        for ats in cand:
            cand[ats] |= cc[ats]
        print(f"  Common Crawl: gh +{len(cc['greenhouse'])}, lever +{len(cc['lever'])}, "
              f"ashby +{len(cc['ashby'])} raw slug(s)")

    if use_search:
        sr = harvest_search(role_queries, headless=headless, channel=channel)
        for ats in cand:
            cand[ats] |= sr[ats]
        if any(sr.values()):
            print(f"  Browser search: gh +{len(sr['greenhouse'])}, lever +{len(sr['lever'])}, "
                  f"ashby +{len(sr['ashby'])} raw slug(s)")
    elif use_web:
        try:
            web = harvest_web()  # legacy no-browser Greenhouse-only fallback
            if web:
                print(f"  web harvest found {len(web)} Greenhouse token(s)")
                cand["greenhouse"] |= web
        except Exception:  # noqa: BLE001
            pass

    total = 0
    for ats in ("greenhouse", "lever", "ashby"):
        total += _validate_and_append(root, ats, cand[ats], max_new_per_ats)
    if not total:
        print("  no new valid boards found.")
    return total
