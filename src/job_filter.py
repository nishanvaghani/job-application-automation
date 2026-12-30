"""The defense filter: skip jobs that clearly need a security clearance, US citizenship
or "U.S. person" status. Three checks: a list of blocked companies, words in the title,
and the job post itself.

Used by every way a job can come in (board scan, MyGreenhouse search, command line).
A job you ask for yourself (a pasted link, Retry, "Apply anyway") is never skipped.

Changes made on the dashboard's "Job Filters" page are stored in config/job_filter.json
and win over discovery.exclude_defense / defense_boards_extra in settings.yaml."""
from __future__ import annotations

import html
import json
import re

from .json_store import JsonStore, _fits, replacing

# Companies skipped from the start. Unblock or add others on the "Job Filters" page.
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

_TITLE_RE = re.compile(
    r"\bitar\b|\bts\s*/\s*sci\b|\bts[ -]?(?:clearance|required)|top secret|\(secret\)|\bclearance\b|\bcleared\b"
    r"|\bpolygraph\b|\b(?:fs|ci|full scope)[ -]?poly\b|\bdod\b|\bu\.?s\.? (?:citizen|person)s?\b", re.I)

# --- the job post ------------------------------------------------------------
# "clearance" alone is not enough: customs, drug and sales clearance are something else.
_CLEARANCE = (r"\bts\s*/\s*sci\b|\btop[ -]secret\b|\bpolygraph\b"
              r"|\b(?:security|secret|secret[- ]level|sci|dod|dhs|doe|government|federal|active|poly) clearances?\b"
              r"|^\W*clearances?(?:\s*:| (?:is |are )?(?:required|requirements?)\b)"
              r"|\b(?:requir(?:es?|ing)|hold|obtain|maintain|possess) (?:an? )?(?:current )?clearances?\b(?!\s+(?:of|from|for|to)\b)"
              r"|\bactive secret(?= (?:is )?(?:required|or|minimum)\b)")
_STATUS = (r"\b(?:u\.?\s?s\.?|united states|american)[\s-]citizen(?:s|ship)?\b|\bu\.?\s?s\.?[\s-]persons?\b"
           r"|\bcitizenship\s*:\s*(?:u\.?\s?s\b|united states\b)"
           r"|(?<!\d )(?-i:\bUSC\b)(?=\s*(?:/|(?:only|required|or gc|or green card|or lpr|and gc)\b))")
_ABOUT_RE = re.compile(f"{_CLEARANCE}|{_STATUS}", re.I)
_CLEARANCE_RE, _STATUS_RE = re.compile(_CLEARANCE, re.I), re.compile(_STATUS, re.I)
_NEEDED_RE = re.compile(
    r"\bmust\b|\brequire[sd]?\b|\brequirements?\b|\bmandatory\b|\bneed(?:s|ed)?\b|\bonly\b|\bhold(?:s|ing)?\b|\bpossess|\bactive\b|\bcurrent\b"
    r"|\bobtain\b|\bmaintain\b|\beligib|\bwith an?\b", re.I)
# The post leaves the door open, or is about something else (equal opportunity, customers).
_SOFT_RE = re.compile(
    r"\bplus\b|\bprefer|\bnice to have\b|\bdesir(?:ed|able)\b|\bbonus\b|\bideally\b|\boptional\b|\badvantage\b|\bnot (?:be )?(?:required|necessary|needed)\b"
    r"|\b(?:may|might|could|some|certain|if|whether)\b[^.]{0,80}\b(?:clearance|citizen|person)"
    r"|\bif (?:required|needed|applicable)\b|\bunsure\b|\bregardless\b|\bwithout regard\b|\bdiscriminat|\bequal opportunity\b|\bnational origin\b"
    r"|\bor\b[^.]{0,80}\b(?:authori[sz]ed to work|work authori[sz]ation|(?:valid|work) visa|obtain (?:\w+ ){0,3}(?:authori[sz]ations?|licen[sc]es?))\b", re.I)
# "... or we get you an export license": citizenship is asked about, not required.
_LICENSE_RE = re.compile(
    r"\beligible\b[^.;]{0,60}\b(?:authori[sz]ations?|licen[sc]es?)\b|\blicen[sc]e exception\b|\bobtaining (?:\w+ ){0,3}licen[sc]es?\b"
    r"|\bunless and until\b|\bshould the (?:position|role|job) require\b", re.I)
_NONE_RE = re.compile(r"\bno (?:\w+ ){0,3}(?:clearances?|citizenship)\b|\bnot (?:be )?(?:required|necessary|needed)\b", re.I)
_VISAS_RE = re.compile(r"\b(?:EAD|OPT|H-?1-?B)\b")
_FIRM_RE = re.compile(r"\b(?:citizenship|persons?(?: status)?|clearance)(?: is| are)? (?:required|mandatory)\b", re.I)
_SOFT_HEADING_RE = re.compile(r"\b(?:nice[ -]to[ -]haves?|preferred|bonus|pluses|desired|desirable|even better|stand out|extra credit|optional)\b", re.I)
_HEADING_RE = re.compile(
    r"\b(?:requirements?|required|qualifications?|responsibilit|what you|who you|about|benefits|must[ -]haves?|minimum|basic|skills|"
    r"compensation|salary|pay|clearance|citizenship|location|eligibility|note)\b", re.I)
_MAX_POST = 60_000          # characters; the longest real posts are under 30,000


def _lines(post: str) -> list[str]:
    """The post's paragraphs and list items as plain text."""
    text = post[:_MAX_POST]
    for _ in range(2):                      # Greenhouse sends its HTML escaped
        text = html.unescape(text)
    text = re.sub("[\u200b-\u200d\u2060\ufeff\u00ad]", "", text)       # invisible characters
    text = re.sub(r"(?i)</?(?:p|li|ul|ol|div|br|h[1-6]|tr|td)\b[^<>]{0,500}>", "\n", text)
    text = re.sub(r"<[^<>]{0,500}>", " ", text)
    return [t for t in (" ".join(line.split()) for line in text.split("\n")) if t]


def _sentences(line: str) -> list[str]:
    line = re.sub(r"\bU\.\s?S\.(?:\s?A\.)?", "U.S", line, flags=re.I)      # its dots end no sentence
    return re.split(r"(?<=[.!?;])\s+", line)


def _required(sentence: str) -> bool:
    if not _ABOUT_RE.search(sentence) or _NONE_RE.search(sentence):
        return False
    if _SOFT_RE.search(sentence) and not _FIRM_RE.search(sentence):
        return False
    if _VISAS_RE.search(sentence) and not re.search(r"\b(?:no|not|without|cannot)\b", sentence, re.I):
        return False
    if _NEEDED_RE.search(sentence):
        # "We serve U.S. citizens and need engineers": the need must be near the words.
        return any(_NEEDED_RE.search(sentence[max(0, m.start() - 80):m.end() + 60]) and not
                   re.search(r"\b(?:serve|help|support|protect|for|of|millions)\W+(?:\w+\W+){0,2}$", sentence[max(0, m.start() - 40):m.start()], re.I)
                   for m in _ABOUT_RE.finditer(sentence))
    return bool(_ABOUT_RE.match(sentence)) and len(sentence) < 120         # a bullet: "TS/SCI", "U.S. Citizen"


def post_reason(post: str) -> str | None:
    """The sentence that rules you out, or None. Only a clear requirement counts."""
    soft = False
    for line in _lines(post or ""):
        if len(line) <= 70 and _SOFT_HEADING_RE.search(line) and not _ABOUT_RE.search(line):
            soft = True
            continue
        about = _ABOUT_RE.search(line)
        if len(line) <= 70 and _HEADING_RE.search(line) and (not about or re.search(r":|\brequire", line)):
            soft = False
        if not about or (soft and not re.search(r"\bmust\b|\brequire[sd]\b", line, re.I)) or (_LICENSE_RE.search(line) and not _CLEARANCE_RE.search(line)):
            continue
        for s in _sentences(line[:5000]):
            if _required(s):
                s = re.sub(r"\bU\.S(?!\.)", "U.S.", s)
                return s if len(s) <= 200 else s[:199] + "…"
    return None


def title_reason(title: str) -> str | None:
    m = _TITLE_RE.search(title or "")
    return m.group().strip(" ()") if m and not re.search(r"\bno (?:\w+ )?clearance", title, re.I) else None


# --- the filter --------------------------------------------------------------
_COMPANY, _TITLE, _POST = "Blocked company: ", "Job title says: ", "Job post says: "


def company_id(name: str) -> str:
    """"Shield AI", "shield-ai" and "shieldai" are one company."""
    return re.sub(r"[\W_]+", "", (name or "").lower())


class JobFilter(JsonStore):
    kind = dict

    def __init__(self, cfg):
        disc = cfg.settings.get("discovery") or {}
        self._default_on = bool(disc.get("exclude_defense", True))
        self._built_in = {company_id(b): str(b) for b in [*sorted(DEFENSE_BOARDS), *(disc.get("defense_boards_extra") or [])]}
        super().__init__(cfg.root / "config" / "job_filter.json")

    # ---------------------------------------------------------------- settings
    # A damaged file must not quietly unblock your companies, so every save also
    # keeps a copy, used until the file is repaired.
    @property
    def _copy(self):
        return self.path.with_name(self.path.name + ".last-good")

    def _last_good(self) -> dict:
        try:
            data = json.loads(self._copy.read_text(encoding="utf-8"))
            self._check(data)
            return data
        except (OSError, ValueError):
            return {}

    def _check(self, data) -> None:
        if not isinstance(data, dict):
            raise ValueError("expected a dict")
        for k, shape in (("on", bool), ("read", bool), ("blocked", [str]), ("allowed", [str])):
            if k in data and not _fits(data[k], shape):
                raise ValueError(f"{k} has the wrong type")

    def _load(self) -> None:
        super()._load()
        if self._damaged and not self._data:
            self._data = self._last_good()

    def _write(self) -> bool:
        ok = super()._write()
        try:
            with replacing(self._copy) as tmp:
                tmp.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            print(f"  ⚠ could not keep a copy of {self.path.name}: {exc}")
        return ok

    @property
    def damaged(self) -> bool:
        with self._lock:
            self._load()
            return self._damaged

    def _get(self) -> dict:
        """The saved choices; anything of the wrong shape counts as not set."""
        with self._lock:
            self._load()
            d = dict(self._data)
        out = {k: d[k] if isinstance(d.get(k), bool) else default
               for k, default in (("on", self._default_on), ("read", True))}
        for k in ("blocked", "allowed"):
            v = d.get(k)
            out[k] = {company_id(x): x for x in v if isinstance(x, str) and company_id(x)} if isinstance(v, list) else {}
        return out

    @property
    def on(self) -> bool:
        return self._get()["on"]

    @property
    def read(self) -> bool:
        return self._get()["read"]

    def set(self, key: str, value: bool) -> bool:
        return key in ("on", "read") and self._change(lambda d: d.__setitem__(key, bool(value)))

    def _change(self, edit) -> bool:
        with self._writing():
            if not self._ready():
                return False
            for k in ("blocked", "allowed"):
                v = self._data.get(k)
                self._data[k] = [x for x in v if isinstance(x, str)] if isinstance(v, list) else []
            edit(self._data)
            return self._write()

    def block(self, name: str) -> bool:
        name = " ".join((name or "").split())
        i = company_id(name)
        if not i or len(name) > 80:
            return False

        def edit(d):
            d["allowed"] = [x for x in d["allowed"] if company_id(x) != i]
            if i not in self._built_in and i not in map(company_id, d["blocked"]):
                d["blocked"].append(name)
        return self._change(edit)

    def unblock(self, name: str) -> bool:
        i = company_id(name)
        if i not in {c["id"] for c in self.companies()}:
            return False

        def edit(d):
            d["blocked"] = [x for x in d["blocked"] if company_id(x) != i]
            if i in self._built_in and i not in map(company_id, d["allowed"]):
                d["allowed"].append(self._built_in[i])
        return self._change(edit)

    def companies(self) -> list[dict]:
        """Every blocked company, yours first."""
        s = self._get()
        return ([{"id": i, "name": n, "yours": True} for i, n in s["blocked"].items()]
                + [{"id": i, "name": n, "yours": False} for i, n in self._built_in.items()
                   if i not in s["allowed"] and i not in s["blocked"]])

    # ---------------------------------------------------------------- the check
    def quick_reason(self, company: str, title: str, name: str = "") -> str | None:
        """What can be told without the job post."""
        return self._quick(self._get(), company, title, name)

    def _quick(self, s: dict, company: str, title: str, name: str) -> str | None:
        if not s["on"]:
            return None
        token, shown = company_id(company), company_id(name)
        # A display name is matched only for companies you added: "Apex" is also the
        # name of firms that are not the rocket maker.
        if token in s["blocked"] or shown in s["blocked"] or (token in self._built_in and token not in s["allowed"]):
            return _COMPANY + (name or company)
        why = title_reason(title)
        return _TITLE + why if why else None

    def reason(self, job, fetch=None) -> str | None:
        """Why this job must be skipped, or None. fetch() returns the job with its post,
        for one that came without."""
        why = self.quick_reason(job.company, job.title, job.company_name)
        s = self._get()
        if why or not (s["on"] and s["read"]):
            return why
        post = job.description
        if not post and fetch:
            full = fetch()
            post = full.description if full else ""
        why = post_reason(post)
        return _POST + why if why else None

    def still_skipping(self):
        """A check for many jobs skipped earlier: would (company, title, detail, name)
        be skipped today? The settings are read once."""
        s = self._get()
        return lambda company, title, detail, name="": bool(
            self._quick(s, company, title, name) or s["on"] and s["read"] and (detail or "").startswith(_POST))

    def still_skips(self, *job) -> bool:
        return self.still_skipping()(*job)
