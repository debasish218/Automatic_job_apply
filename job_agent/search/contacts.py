"""Recruiter / HR contact discovery via web search and the company's own pages. No LLM.

Rules:
- An email is kept only if it literally appears in a search snippet or a fetched page.
- It must belong to the company: the company's domain, a domain named after the company, an address printed in the
  job posting itself, or a free-mail address printed next to the company name and a hiring phrase.
- Data-broker sites (which publish inferred/guessed addresses) are excluded entirely.
- Masked or pattern addresses (e.g. j***@x.com, {first}.{last}@x.com) are rejected.
Gemini double-checks the chosen address later, together with the job, before any draft is written.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from types import SimpleNamespace

from pydantic import BaseModel, Field

from ..recruiter import EMAIL_RE, classify_startup, is_legal_contact
from .fetch import PageFetcher, host_of, is_data_broker, is_never_fetch
from .searx import SearxClient, SearxError

log = logging.getLogger(__name__)

FREE_MAIL = ("gmail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com", "rediffmail.com", "live.com")


@dataclass
class Source:
    sid: int
    url: str
    title: str
    snippet: str
    page_text: str = ""             # only emails' surrounding context is kept to bound prompt size
    fetched: bool = False

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.snippet}\n{self.page_text}"


@dataclass
class FoundContact:
    name: str | None
    designation: str | None
    email: str | None
    linkedin: str | None
    source_url: str
    evidence: str
    verification: str              # verified_on_page | search_snippet | linkedin_search_result
    kind: str                      # recruiter | hr_inbox | careers_inbox | job_post_contact | other
    domain_match: bool | None


STARTUP_NOTE = ""        # kept for compatibility; contacts are no longer chosen by an LLM

# Hosts that are never a company's own website (news, social, databases, job boards).
NOT_COMPANY_SITE = re.compile(
    r"linkedin|facebook|twitter|x\.com|instagram|youtube|crunchbase|tracxn|wikipedia|inc42|yourstory|entrackr|"
    r"economictimes|indiatimes|techcrunch|medium\.com|glassdoor|ambitionbox|naukri|zaubacorp|tofler|pitchbook|"
    r"cbinsights|google\.|vccircle|moneycontrol|business-standard|livemint|thehindu|prnewswire|github\.com|"
    r"wellfound|angel\.co|ycombinator|f6s|apollo|rocketreach|zoominfo|owler|startupindia|dealroom|indeed|foundit|"
    r"shine\.com|hirist|iimjobs|cutshort|instahyre|lever\.co|greenhouse\.io|ashbyhq|myworkdayjobs|smartrecruiters|"
    r"timesjobs|monster|internshala|apna\.co|workindia|quikr|justdial|indiamart|reddit|quora", re.I)
HIRING_NEAR_RE = re.compile(r"resume|\bcv\b|apply|hiring|career|job|opening|recruit|talent|hr\b|send|share|"
                            r"mail (us|your)|reach out|interested candidates", re.I)
OTHER_FUNCTION_RE = re.compile(r"accounting|finance|\bca\b|chartered|sales|telecall|voice process|bpo|nurse|"
                               r"pharma|teacher|faculty|driver|warehouse|delivery boy|customer support|tele ?sales",
                               re.I)


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def name_matches_host(company: str, host: str) -> bool:
    """Is this host plausibly the company's own website? (its first label contains the company name)"""
    key = _key(re.sub(r"\b(private|pvt|limited|ltd|llp|inc|technologies|technology|solutions|labs?|india|"
                      r"software|systems|services|consulting|group|ai)\b\.?", " ", (company or "").lower()))
    first = _key((company or "").split()[0]) if (company or "").split() else ""
    label = _key(host.split(".")[0] if not host.startswith("www.") else host.split(".")[1])
    if not label or len(label) < 3:
        return False
    return bool((key and len(key) >= 3 and (key in label or (len(label) >= 4 and label in key)))
                or (len(first) >= 4 and first == label))


def email_domain_is_company(company: str, email_domain: str) -> bool:
    """Stricter than name_matches_host, for an email when the company's website is not known: the domain must BE
    the company name (plus a common suffix like 'ai' or 'tech'), not merely contain it — 'Sia' must not accept
    siasgroupco.com or sia-partners.com."""
    key = _key(re.sub(r"\b(private|pvt|limited|ltd|llp|inc|technologies|technology|solutions|labs?|india|"
                      r"software|systems|services|consulting|group|co)\b\.?", " ", (company or "").lower()))
    label = _key(email_domain.split(".")[0])
    if len(key) < 3 or not label:
        return False
    return label in {key, key + "ai", key + "tech", key + "labs", key + "india", key + "hq", key + "inc",
                     key + "global", key + "io", key + "app", "get" + key, "try" + key, "hello" + key}


def pick_company_site(name: str, results) -> str | None:
    """Choose the company's own domain from search results: the host must contain the company name."""
    for r in results:
        h = host_of(r.url)
        if h and not NOT_COMPANY_SITE.search(h) and name_matches_host(name, h):
            return h.removeprefix("www.")
    return None


def _email_contexts(text: str, width: int = 220, limit: int = 6) -> str:
    chunks = []
    for m in list(EMAIL_RE.finditer(text))[:limit]:
        chunks.append(text[max(0, m.start() - width): m.end() + 60].replace("\n", " "))
    return "\n...\n".join(chunks)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def company_domain_from_url(url: str | None) -> str | None:
    if not url:
        return None
    h = host_of(url if "://" in url else f"https://{url}")
    return h or None


class ContactFinder:
    def __init__(self, searx: SearxClient, fetcher: PageFetcher, gemini=None, max_pages: int = 4):
        self.searx = searx
        self.fetcher = fetcher
        self.gemini = gemini
        self.max_pages = max_pages

    def _queries(self, company: str, domain: str | None, deep: bool = False, startup: bool = False) -> list[str]:
        if startup:
            q = [f'"{company}" founder CTO email' + (f" {domain}" if domain else " startup"),
                 f'"{company}" careers hiring AI engineer' + (f" site:{domain}" if domain else "")]
            if deep:
                q += [f'"{company}" hiring "send your resume" OR "reach out" OR "email us" OR "write to us"',
                      f'"{company}" founder hiring engineers site:linkedin.com/posts',
                      f'"@{domain}"' if domain else f'"{company}" startup contact email']
            return q
        q = [f"{company} HR recruiter email India careers",
             f"{company} talent acquisition India LinkedIn"]
        if deep:   # where recruiter emails actually get published: hiring posts and "send your CV" lines
            q += [f'"{company}" hiring "share your resume" OR "send your CV" OR "drop your CV" email',
                  f"{company} recruiter hiring India email site:linkedin.com/posts",
                  f"{company} careers email id HR recruitment contact" + (f" {domain}" if domain else ""),
                  f'"{company}" "@{domain}" hiring resume' if domain else f'"{company}" HR email id for jobs India']
        return q

    @staticmethod
    def _direct_pages(domain: str | None) -> list[str]:
        if not domain:
            return []
        base = f"https://{domain}"
        return [f"{base}/careers", f"{base}/contact", f"{base}/contact-us", f"{base}/careers/", f"{base}/about",
                f"{base}/jobs", f"{base}"]

    def find(self, company: str, title: str, location: str, job_url: str, job_text: str,
             domain_hint: str | None, deep: bool = False,
             startup: bool = False) -> tuple[list[FoundContact], str | None, list[str]]:
        """Returns (contacts, company_domain, queries_used). deep=True adds email-focused searches;
        startup=True targets founders and team inboxes of an early-stage company instead of recruiters."""
        sources: list[Source] = []
        # Source 0: the job posting itself (emails printed in the JD are the most relevant)
        if job_text and EMAIL_RE.search(job_text):
            sources.append(Source(0, job_url, f"Job posting: {title}", "", _email_contexts(job_text), True))
        seen = {job_url}
        queries = self._queries(company, domain_hint, deep, startup)
        per_query = 12 if deep else 8
        for q in queries:
            try:
                results = self.searx.search(q)
            except SearxError as e:
                log.warning("%s", e)
                continue
            # results whose snippet already shows an email are always kept
            results.sort(key=lambda r: not EMAIL_RE.search(r.snippet or ""))
            for i, r in enumerate(results):
                if i >= per_query and not EMAIL_RE.search(r.snippet or ""):
                    break
                if r.url in seen or is_data_broker(r.url):
                    continue
                seen.add(r.url)
                sources.append(Source(len(sources), r.url, r.title, r.snippet))
        if not domain_hint:                           # the company's own site may be among the results
            domain_hint = pick_company_site(company, [SimpleNamespace(url=s.url) for s in sources])
        # The company's own careers/contact pages (no search query needed; robots.txt respected)
        for u in self._direct_pages(domain_hint):
            if u in seen:
                continue
            seen.add(u)
            page = self.fetcher.fetch(u)
            if page.ok and EMAIL_RE.search(page.text):
                sources.append(Source(len(sources), u, f"{company} official page", "", _email_contexts(page.text), True))
        # Fetch promising, permitted pages from search results to look for published emails
        fetched, limit = 0, (self.max_pages + 3 if deep else self.max_pages)
        cname = _norm(company).split(" ")[0] if company else ""

        def promise(s: Source) -> int:
            blob = _norm(s.url + " " + s.title + " " + s.snippet)
            score = 0
            score += 3 if re.search(r"e-?mail|@|send (your )?(cv|resume)|share (your )?(cv|resume)", blob) else 0
            score += 2 if (cname and cname in blob) or (domain_hint and domain_hint in s.url) else 0
            score += 1 if re.search(r"career|job|contact|hr|recruit|hiring", blob) else 0
            return score

        for s in sorted(sources, key=promise, reverse=True):
            if fetched >= limit:
                break
            if s.fetched or is_never_fetch(s.url) or promise(s) < 3:
                continue
            page = self.fetcher.fetch(s.url)
            fetched += 1
            if page.ok:
                s.page_text = _email_contexts(page.text)
                s.fetched = True
        if not sources:
            return [], domain_hint, queries
        return self._select(company, sources, domain_hint, job_url, startup), domain_hint, queries

    def _select(self, company: str, sources: list[Source], domain: str | None, job_url: str,
                startup: bool = False) -> list[FoundContact]:
        """Every address literally present in the sources that clearly belongs to this company, ranked:
        careers / HR / jobs inboxes and addresses printed in the posting first, general inboxes (info@) last."""
        result: dict[str, FoundContact] = {}
        for src in sources:
            text = src.text
            in_posting = src.sid == 0 and src.url == job_url and src.title.startswith("Job posting")
            for m in EMAIL_RE.finditer(text):
                email = m.group(0).strip(".").lower()
                if "*" in email or "{" in email or email.endswith((".png", ".jpg", ".svg", ".gif", ".webp")):
                    continue
                kind = classify_startup(email)
                if kind is None:
                    continue                                    # noreply@, privacy@, sales@, support@ …
                ctx = " ".join(text[max(0, m.start() - 160): m.end() + 80].split())
                if is_legal_contact(src.url, ctx):
                    continue                                    # privacy / grievance officer, terms page
                ed = email.split("@")[1]
                dm = bool(domain and (ed == domain or ed.endswith("." + domain) or domain.endswith("." + ed)))
                named = email_domain_is_company(company, ed)
                free = ed in FREE_MAIL
                if not (dm or named or in_posting):
                    mentions = _key(company)[:12] in _key(ctx) if _key(company) else False
                    if not (free and mentions and HIRING_NEAR_RE.search(ctx)):
                        continue                                # another company's address
                if in_posting:
                    k = "job_post_contact"
                elif kind == "careers_inbox":
                    k = "careers_inbox"
                elif kind == "general_inbox":
                    k = "general_inbox"
                elif re.match(r"^(ceo|cto|coo|founders?|co-?founders?)$", email.split("@")[0]):
                    k = "founder"
                else:
                    k = "recruiter" if HIRING_NEAR_RE.search(ctx) else "team_member"
                if OTHER_FUNCTION_RE.search(ctx) and k != "general_inbox":
                    k = "other_function"
                verification = "verified_on_page" if (src.fetched and email in src.page_text.lower()) \
                    else "search_snippet"
                fc = FoundContact(None, None, email, None, src.url, ctx[:300], verification, k,
                                  dm or named or None)
                prev = result.get(email)
                if prev is None or (prev.verification != "verified_on_page" and verification == "verified_on_page"):
                    result[email] = fc
        rank = {"job_post_contact": 0, "careers_inbox": 0, "hr_inbox": 0, "recruiter": 1, "founder": 2,
                "team_member": 3, "general_inbox": 5, "other_function": 9}
        return sorted(result.values(), key=lambda f: (rank.get(f.kind, 4), not f.domain_match,
                                                      f.verification != "verified_on_page"))


# ---------------------------------------------------------------- Gemini picks the company's own website
class _SiteChoice(BaseModel):
    domain: str = Field(description="The hiring company's own website domain, exactly as in one of the result URLs "
                                    "(e.g. 'acme.ai'), or empty if none of the results is clearly its own website")
    confidence: str = Field(description="high | medium | low")


SITE_PROMPT = """Which search result is the official website of this company?
Company: "{company}"
What we know about it: {context}

Rules: choose only a result that is clearly THIS company's own website (not a job board, news site, directory,
LinkedIn, or a different company with a similar name in another country or industry). Return its domain exactly
as in the URL. If unsure, return an empty domain.

RESULTS:
{results}
"""


def choose_company_site(gemini, company: str, context: str, results) -> str | None:
    """One light Gemini call. The answer must be one of the result hosts (no invented domains)."""
    hosts = {}
    lines = []
    for i, r in enumerate(results[:12]):
        h = host_of(r.url).removeprefix("www.")
        if not h or NOT_COMPANY_SITE.search(h) or is_data_broker(r.url):
            continue
        hosts.setdefault(h, r.url)
        lines.append(f"[{i}] {r.url}\n    {r.title}\n    {(r.snippet or '')[:200]}")
    if not lines:
        return None
    out = gemini.generate_json(SITE_PROMPT.format(company=company, context=context[:600], results="\n".join(lines)),
                               _SiteChoice, temperature=0, task="light")
    d = (out.domain or "").strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.")
    d = d.split("/")[0]
    if not d or out.confidence.lower() == "low":
        return None
    for h in hosts:                       # must be one of the results
        if h == d or h.endswith("." + d) or d.endswith("." + h):
            return d
    return None
