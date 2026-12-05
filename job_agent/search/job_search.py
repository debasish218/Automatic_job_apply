"""Discover individual job postings on job sites through web search."""
from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from ..filters import is_india
from ..sources.base import JobPosting, html_to_text
from .fetch import Page, PageFetcher
from .searx import SearchResult

log = logging.getLogger(__name__)

# Individual-posting URL patterns (listing/search pages are ignored).
POSTING_PATTERNS: dict[str, re.Pattern] = {
    "naukri": re.compile(r"naukri\.com/job-listings-[\w-]+", re.I),
    "linkedin": re.compile(r"linkedin\.com/jobs/view/[\w%-]+", re.I),
    "indeed": re.compile(r"indeed\.com/(viewjob\?|rc/clk\?|m/viewjob\?|cmp/[^/]+/jobs/)", re.I),
    "foundit": re.compile(r"foundit\.in/job/[\w-]+", re.I),
    "hirist": re.compile(r"hirist\.(tech|com)/j/[\w-]+", re.I),
    "iimjobs": re.compile(r"iimjobs\.com/j/[\w-]+", re.I),
    "cutshort": re.compile(r"cutshort\.io/job/[\w-]+", re.I),
    "wellfound": re.compile(r"wellfound\.com/jobs/\d+", re.I),
    "instahyre": re.compile(r"instahyre\.com/job-\d+", re.I),
    "shine": re.compile(r"shine\.com/jobs/[\w-]+/[\w-]+/\d+", re.I),
    "greenhouse": re.compile(r"greenhouse\.io/[\w-]+/jobs/\d+", re.I),
    "lever": re.compile(r"jobs\.lever\.co/[\w.-]+/[0-9a-f-]{36}", re.I),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/[\w.%-]+/[0-9a-f-]{36}", re.I),
    "workday": re.compile(r"myworkdayjobs\.com/.+/job/", re.I),
    "smartrecruiters": re.compile(r"jobs\.smartrecruiters\.com/[\w-]+/\d+", re.I),
}

SITE_FILTERS = {
    "naukri": "site:naukri.com",
    "linkedin": "site:linkedin.com/jobs/view",
    "foundit": "site:foundit.in/job",
    "hirist": "site:hirist.tech",
    "indeed": "site:in.indeed.com",
    "cutshort": "site:cutshort.io/job",
    "wellfound": "site:wellfound.com/jobs",
    "instahyre": "site:instahyre.com",
    "iimjobs": "site:iimjobs.com",
    "ats": "(site:jobs.lever.co OR site:boards.greenhouse.io OR site:job-boards.greenhouse.io OR "
           "site:jobs.ashbyhq.com OR site:myworkdayjobs.com)",
    "web": "",
}
EXPERIENCE_PHRASES = ["0-2 years", "1-3 years", "1-2 years", "2 years experience", "junior"]
SEARCH_CITIES = ["Hyderabad", "Bangalore", "Pune", "Chennai", "Noida", "Gurgaon", "Mumbai", "Kolkata", "India"]


def site_of(url: str) -> str | None:
    for name, pat in POSTING_PATTERNS.items():
        if pat.search(url):
            return name
    return None


def canonical_url(url: str) -> str:
    p = urlparse(url)
    q = parse_qs(p.query)
    keep = {k: v for k, v in q.items() if k in ("jk", "vjk", "gh_jid", "jobId", "id")}
    host = p.netloc.lower().replace("in.linkedin.com", "www.linkedin.com").replace("m.", "", 1) \
        if p.netloc.lower().startswith("m.") else p.netloc.lower().replace("in.linkedin.com", "www.linkedin.com")
    return urlunparse((p.scheme, host, p.path.rstrip("/"), "", urlencode(keep, doseq=True), ""))


def build_queries(roles: list[str]) -> list[str]:
    """Deterministic, de-duplicated query set: role x experience phrase x site, plus city-specific web queries."""
    qs: list[str] = []
    for i, role in enumerate(roles):
        for j, (site, flt) in enumerate(SITE_FILTERS.items()):
            exp = EXPERIENCE_PHRASES[(i + j) % len(EXPERIENCE_PHRASES)]
            loc = "India" if site in ("linkedin", "ats", "wellfound") else SEARCH_CITIES[(i + j) % len(SEARCH_CITIES)]
            qs.append(f'"{role}" {exp} {loc} {flt}'.strip())
        for city in SEARCH_CITIES[:-1]:
            qs.append(f'"{role}" job {city} 0-2 years experience apply')
    return list(dict.fromkeys(qs))


# ---------------------------------------------------------------- structured data
def _first(v):
    return v[0] if isinstance(v, list) and v else v


def _ld_location(ld: dict) -> str:
    locs = ld.get("jobLocation") or []
    locs = locs if isinstance(locs, list) else [locs]
    parts = []
    for loc in locs:
        addr = (loc or {}).get("address") or {}
        if isinstance(addr, dict):
            country = addr.get("addressCountry")
            country = country.get("name") if isinstance(country, dict) else country
            parts.append(", ".join(str(x) for x in (addr.get("addressLocality"), addr.get("addressRegion"), country) if x))
    if ld.get("jobLocationType") == "TELECOMMUTE":
        parts.append("Remote")
    return "; ".join(p for p in parts if p)


def _ld_experience(ld: dict) -> tuple[str | None, float | None]:
    e = ld.get("experienceRequirements")
    if isinstance(e, dict) and e.get("monthsOfExperience") is not None:
        months = float(e["monthsOfExperience"])
        return f"{months / 12:g} years (structured data)", months / 12
    if isinstance(e, str):
        return e, None
    return None, None


@dataclass
class Candidate:
    posting: JobPosting
    site: str
    snippet: str
    page_status: str
    structured: bool
    company_url: str | None = None
    experience_text: str | None = None
    min_years: float | None = None
    valid_through: str | None = None
    extra: dict = field(default_factory=dict)


def from_json_ld(ld: dict, url: str, site: str, snippet: str) -> Candidate:
    org = _first(ld.get("hiringOrganization")) or {}
    org = org if isinstance(org, dict) else {"name": str(org)}
    exp_text, min_years = _ld_experience(ld)
    desc = html_to_text(html.unescape(ld.get("description") or ""))
    p = JobPosting(source=f"search:{site}", external_id=canonical_url(url), company=(org.get("name") or "").strip(),
                   title=html.unescape(ld.get("title") or "").strip(), location=_ld_location(ld), url=url,
                   description=desc, posted_at=ld.get("datePosted"))
    return Candidate(p, site, snippet, "fetched", True, org.get("sameAs") or org.get("url"), exp_text, min_years,
                     ld.get("validThrough"))


# ---------------------------------------------------------------- rule-based extraction (no LLM)
# Search-result titles and snippets of the big job sites follow fixed patterns: read title, company and location
# from them. Each pattern is tried on "title" or "snippet".
_ROW_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("snippet", re.compile(r"Apply for (?P<t>.+?) at (?P<c>.+?) in (?P<l>.+?)\.\s", re.S)),            # LinkedIn
    ("title", re.compile(r"^(?P<c>.+?) hiring (?P<t>.+?) in (?P<l>.+?)\s*[|·-]\s*LinkedIn", re.I)),
    ("title", re.compile(r"^(?P<t>.+?) at (?P<c>.+?) [—–-] (?P<l>.+?)\s*[|-]\s*LinkedIn", re.I)),
    ("snippet", re.compile(r"(?:^|[·.]\s*)(?:Posted [\d:]+ [AP]M )?(?P<c>[^.·]+?) is hiring an? (?P<t>.+?) with "
                           r"[\d.]+ ?[-–] ?[\d.]+ Years of Experience in (?P<l>[^.]+?)\.", re.I)),       # foundit
    ("title", re.compile(r"^(?P<t>.+?) with [\d.]+ ?[-–] ?[\d.]+ Years of Experience at (?P<c>.+?)"
                         r"(?: in (?P<l>.+?))?(?:\s*(?:\.\.\.|…|-\s*foundit).*)?$", re.I)),
    ("title", re.compile(r"^(?P<t>.+?) Job in (?P<c>.+?)(?: at (?P<l>.+?))?(?:\s*(?:\.\.\.|…|[|-]\s*Shine).*)?$",
                         re.I)),
    ("title", re.compile(r"^(?P<t>.+?) - (?P<c>.+?) - (?P<l>.+?) - [\d\s]+to[\d\s]+years?", re.I)),   # Naukri
    ("title", re.compile(r"^(?P<t>.+?) - (?P<c>.+?) - (?P<l>.+?)\s*[|-]\s*(?:Indeed|Naukri|Instahyre|Cutshort)", re.I)),
    ("title", re.compile(r"^(?P<t>.+?) (?:at|@) (?P<c>[^|–—-]+?)(?:\s*[|–—-]\s*(?P<l>[^|]+?))?(?:\s*\|.*)?$", re.I)),
]
_SITE_WORDS = re.compile(r"\s*[|-]\s*(linkedin( jobs)?|indeed(\.com)?|naukri(\.com)?|foundit|shine(\.com)?|"
                         r"hirist|iimjobs|cutshort|wellfound|instahyre)\b.*$", re.I)
CLOSED_RE = re.compile(r"no longer accepting applications|this job (has )?(expired|is closed)|job (is )?closed|"
                       r"position (has been )?filled|applications? (are )?closed|job no longer available", re.I)
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def _clean_part(v: str | None) -> str:
    v = html.unescape(v or "")
    v = _SITE_WORDS.sub("", v)
    v = re.sub(r"\s*(\.\.\.|…)\s*$", "", v)
    return re.sub(r"\s+", " ", v).strip(" -|·,")


def parse_search_row(title: str, snippet: str) -> tuple[str, str, str]:
    """(job title, company, location) read from a search result; empty strings when not found."""
    title, snippet = html.unescape(title or ""), html.unescape(snippet or "")
    for where, rx in _ROW_PATTERNS:
        m = rx.search(title if where == "title" else snippet)
        if not m:
            continue
        t, c = _clean_part(m.group("t")), _clean_part(m.group("c"))
        if c.lower() in ("", "...", "…") or c.lower().endswith(" at"):
            continue
        loc = _clean_part(m.groupdict().get("l"))
        if t and c and len(c) <= 80 and len(t) <= 140:
            return t, c, loc
    return _clean_part(title), "", ""


def posted_from_snippet(snippet: str, today: datetime | None = None) -> str | None:
    """'Nov 4, 2026 · …' or '6 days ago · …' at the start of a snippet -> ISO date."""
    today = today or datetime.now(timezone.utc)
    s = (snippet or "").strip()
    m = re.match(r"([A-Z][a-z]{2})[a-z]* (\d{1,2}), (\d{4})", s)
    if m and m.group(1).lower() in _MONTHS:
        return datetime(int(m.group(3)), _MONTHS.index(m.group(1).lower()) + 1, int(m.group(2)),
                        tzinfo=timezone.utc).isoformat()
    m = re.match(r"(\d{1,3}) (minute|hour|day|week|month)s? ago", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        days = {"minute": 0, "hour": 0, "day": n, "week": 7 * n, "month": 30 * n}[unit]
        return (today - timedelta(days=days)).isoformat()
    return None


def extract_by_rules(r: SearchResult, page: Page, site: str) -> Candidate | None:
    """Job details from the search result (and the page text if it could be read), without any LLM."""
    t, company, loc = parse_search_row(r.title, r.snippet)
    if not company or not t:
        return None
    page_text = page.text[:8000] if page.ok else ""
    desc = page_text or f"{r.title}\n{r.snippet}"
    blob = f"{r.title}\n{r.snippet}\n{page_text[:4000]}"
    p = JobPosting(source=f"search:{site}", external_id=canonical_url(r.url), company=company, title=t,
                   location=loc, url=r.url, description=desc, posted_at=posted_from_snippet(r.snippet))
    c = Candidate(p, site, r.snippet, page.status, False, None)
    c.extra = {"closed": bool(CLOSED_RE.search(blob)), "is_india": bool(is_india(f"{loc} {r.title} {r.snippet}"))}
    return c


def is_stale(posted: str | None, valid_through: str | None, max_age_days: int) -> str | None:
    now = datetime.now(timezone.utc)
    for label, val in (("posted", posted), ("valid through", valid_through)):
        if not val:
            continue
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if label == "posted" and now - dt > timedelta(days=max_age_days):
            return f"posted {dt.date()} (older than {max_age_days} days)"
        if label == "valid through" and dt < now:
            return f"expired on {dt.date()}"
    return None


def build_candidate(fetcher: PageFetcher, r: SearchResult, site: str) -> Candidate | None:
    """Structured data (JSON-LD) when the page has it, otherwise the search result's fixed patterns. No LLM."""
    page = fetcher.fetch(r.url)
    if page.ok and page.job_postings:
        c = from_json_ld(page.job_postings[0], r.url, site, r.snippet)
        c.extra["closed"] = bool(CLOSED_RE.search(page.text[:6000]))
        return c
    return extract_by_rules(r, page, site)
