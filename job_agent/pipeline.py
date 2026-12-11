"""UI-independent orchestration. The web dashboard (and later a scheduler) drive these methods."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import db as dbm
from .config import Settings
from .filters import entry_level_reason, extract_min_years, is_india, title_check, title_min_years
from .gemini_client import GeminiBusy, GeminiClient, GeminiError
from .gmail_client import GmailClient
from .keywords import best_variant, family_of, is_large_company, keyword_match, skills_in
from .matcher import JobVerdict, verify_job
from .recruiter import USER_PROVIDED, emails_in_text, is_valid_email
from .resume import ResumeBundle
from .templates import job_email, skills_line
from .search.contacts import ContactFinder, company_domain_from_url
from .search.fetch import PageFetcher
from .search.job_search import build_candidate, build_queries, canonical_url, is_stale, site_of
from .search.searx import SearxClient, SearxError, SearchResult

log = logging.getLogger(__name__)


def resolve_attachment(stored: str, resumes_dir: Path) -> Path:
    """Attachment paths are stored as absolute paths of the machine that drafted the email. When the database
    moves between machines (laptop <-> daily cloud run), find the same resume file in this machine's folder."""
    p = Path(stored)
    if p.exists():
        return p
    local = resumes_dir / p.name
    return local if local.exists() else p


class QuotaExhausted(RuntimeError):
    """All Gemini models are out of free quota for today."""


@dataclass
class PassReport:
    queries: int = 0
    results: int = 0
    postings_seen: int = 0
    new_jobs: int = 0
    ready: int = 0
    filtered: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class SendResult:
    ok: bool
    message: str


class Pipeline:
    def __init__(self, settings: Settings, gemini: GeminiClient, resume: ResumeBundle, db: dbm.Database,
                 searx: SearxClient, fetcher: PageFetcher, gmail: GmailClient | None,
                 on_event: Callable[[str, str, int | None], None] | None = None):
        self.s = settings
        self.gemini = gemini
        self.resume = resume
        self.db = db
        self.searx = searx
        self.fetcher = fetcher
        self.gmail = gmail
        self.gmail_ready = False
        self.contacts = ContactFinder(searx, fetcher)
        self.variant_texts = {k: v.text for k, v in resume.variants.items()} if resume else {}
        self.resume_skills = set(skills_in("\n".join(self.variant_texts.values())))
        self.llm_paused_until = 0.0             # Gemini out of quota / overloaded: keep working without it
        self.search_blocked: dict[str, str] = {}   # engines that refused our searches (set when all do)
        self.site_llm_left = 15                 # Gemini website look-ups per run (light model)
        self.queries = build_queries(settings.target_roles)
        self._emit = on_event or (lambda msg, level, job_id: None)
        self.status_text = "idle"
        self._lock = threading.RLock()          # serialises Gemini-heavy actions between worker and UI

    def event(self, msg: str, level: str = "info", job_id: int | None = None) -> None:
        log.info(msg)
        self.db.log_event(msg, level, job_id)
        self._emit(msg, level, job_id)

    def _gemini(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except GeminiBusy:
            raise
        except GeminiError as e:
            if "No Gemini model available" in str(e):
                raise QuotaExhausted(str(e)) from e
            raise

    # ============================================================== discovery
    def resume_unfinished(self, stop: threading.Event) -> None:
        """Jobs left half-done: old 'waiting for Gemini' jobs get the keyword check; short-listed jobs that have an
        email but were not yet double-checked by Gemini (it was busy or out of quota) get their check + draft."""
        for job in self.db.jobs_with_status(dbm.NEW):
            if stop.is_set():
                return
            if self.keyword_analyse(job["id"]):
                self.discover_contacts(job["id"])
        for j in self.db.list_jobs([dbm.PENDING]):
            if stop.is_set() or self.llm_paused():
                return
            if j["emails_found"] and not j.get("verified") and j["email_status"] in (None, "replaced"):
                self.auto_draft(j["id"])

    def run_pass(self, stop: threading.Event) -> PassReport:
        rep = PassReport()
        self.resume_unfinished(stop)
        due = self.db.due_queries(self.queries, self.s.query_cooldown_hours, self.s.queries_per_pass)
        if not due:
            self.event("All search queries ran within the cooldown window; nothing new to search yet.")
            return rep
        blocked_streak = 0
        for q in due:
            if stop.is_set():
                break
            self.status_text = f"Searching: {q}"
            try:
                results = self.searx.search(q, time_range="month")
            except SearxError as e:
                rep.errors.append(str(e))
                self.event(f"Search failed: {e}", "warn")
                continue
            rep.queries += 1
            rep.results += len(results)
            refused = self.searx.last_unresponsive
            if not results and len(refused) >= 4:
                blocked_streak += 1
                if blocked_streak >= 4:
                    self.search_blocked = refused
                    self.event("Search engines are refusing this machine's searches ("
                               + ", ".join(f"{k}: {v}" for k, v in sorted(refused.items()))
                               + "); job search stopped for this run.", "warn")
                    break
            else:
                blocked_streak = 0
            postings = [(r, site_of(r.url)) for r in results]
            postings = [(r, s) for r, s in postings if s]
            rep.postings_seen += len(postings)
            new = 0
            for r, site in postings:
                if stop.is_set():
                    break
                try:
                    outcome = self._process_result(r, site, rep)
                except (QuotaExhausted, GeminiBusy):
                    raise
                except Exception as e:      # one bad posting must not stop discovery
                    log.exception("Failed to process %s", r.url)
                    rep.errors.append(f"{r.url}: {e}")
                    self.event(f"Skipped a posting that could not be processed ({type(e).__name__}: {e}): {r.url}",
                               "warn")
                    continue
                new += outcome == "new"
            self.db.record_query(q, len(results), len(postings))
            self.event(f"Query «{q}» → {len(results)} results, {len(postings)} job postings, {new} new")
        self.status_text = "idle"
        return rep

    def _quick_reject(self, r: SearchResult) -> str | None:
        """Cheap checks on the search title/snippet before spending a page fetch."""
        title = r.title.split(" | ")[0]
        keep, reason = title_check(title)
        if not keep and reason.startswith("senior"):
            return reason
        yrs, _ = extract_min_years(f"{r.title}. {r.snippet}")
        if yrs is None:
            yrs = title_min_years(title)
        if yrs is not None and yrs > self.s.max_required_years:
            return f"requires {yrs:g}+ years (search snippet)"
        return None

    def _process_result(self, r: SearchResult, site: str, rep: PassReport) -> str:
        ext_id = canonical_url(r.url)
        if self.db.job_exists(ext_id):
            return "seen"
        why = self._quick_reject(r)
        if why:
            rep.filtered += 1
            return "rejected"
        self.status_text = f"Reading posting: {r.title[:70]}"
        cand = build_candidate(self.fetcher, r, site)          # structured data or fixed patterns, no LLM
        if cand is None:
            return "incomplete"
        p = cand.posting
        if not p.company or not p.title:
            return "incomplete"
        job = p.to_dict() | {"site": site, "snippet": r.snippet, "page_status": cand.page_status,
                             "company_domain": company_domain_from_url(cand.company_url)}
        job_id, is_new = self.db.upsert_job(job)
        if not is_new:
            return "duplicate"
        rep.new_jobs += 1
        # deterministic filters with recorded reasons
        reason = None
        if cand.extra.get("closed"):
            reason = "posting says it is closed"
        elif not (is_india(p.location) or cand.extra.get("is_india")):
            reason = f"not in India ({p.location or 'location unknown'})"
        elif self.s.reject_large_companies and is_large_company(p.company):
            reason = "large company / MNC (apply on their careers site; no cold email)"
        else:
            keep, why = title_check(p.title)
            if not keep:
                reason = why
        if not reason:
            reason = is_stale(p.posted_at, cand.valid_through, self.s.max_posting_age_days)
        min_years = cand.min_years
        exp_text = cand.experience_text
        if min_years is None and title_min_years(p.title) is not None:
            min_years, exp_text = title_min_years(p.title), f"in the title: {p.title}"
        if min_years is None:
            min_years, snippet = extract_min_years(f"{r.title}. {r.snippet}\n{p.description}")
            exp_text = exp_text or snippet
        self.db.set_job_experience(job_id, exp_text, min_years)
        if not reason and min_years is not None and min_years > self.s.max_required_years:
            reason = f"requires {min_years:g}+ years"
        if not reason:
            reason = entry_level_reason(f"{r.title}. {r.snippet}\n{p.description}")
        if reason:
            self.db.set_job_status(job_id, dbm.FILTERED, reason)
            rep.filtered += 1
            self.event(f"Filtered: {p.title} @ {p.company} — {reason}", "muted", job_id)
            return "new"
        if not self.keyword_analyse(job_id):
            rep.filtered += 1
            return "new"
        self.discover_contacts(job_id)
        self.auto_draft(job_id)
        rep.ready += 1
        return "new"

    # ============================================================== analysis
    def keyword_analyse(self, job_id: int) -> bool:
        """Keyword relevance (no LLM). Short-lists the job (PENDING) or filters it. Returns True if kept."""
        job = self.db.get_job(job_id)
        text = f"{job.get('snippet') or ''}\n{job.get('description') or ''}"
        km = keyword_match(job["title"], text, self.resume_skills)
        resume_key = best_variant(self.variant_texts, job["title"], text)
        self.db.save_analysis(job_id, {
            "score": km.score, "matching_skills": km.matching, "missing_skills": km.missing,
            "required_experience": job.get("experience_req") or "Not stated",
            "experience_comparison": "", "experience_gap": bool((job.get("min_years") or 0) > 1.75),
            "relevance": "high" if km.score >= 70 else "medium" if km.score >= self.s.min_keyword_score else "low",
            "recommendation": "consider" if km.score >= self.s.min_keyword_score else "skip",
            "reasoning": f"Keyword check: {km.summary}" if km.summary else "Keyword check",
            "best_resume": resume_key, "company_highlights": [], "model": "keywords", "verified": False})
        if km.score < self.s.min_keyword_score:
            self.db.set_job_status(job_id, dbm.FILTERED, f"keyword match {km.score}/100 ({km.summary})")
            self.event(f"Low keyword match {km.score}/100: {job['title']} @ {job['company']}", "muted", job_id)
            return False
        self.db.set_job_status(job_id, dbm.PENDING, f"keyword match {km.score}/100 — Gemini checks it once an "
                                                    f"email is found")
        self.event(f"Short-listed {km.score}/100: {job['title']} @ {job['company']} ({job.get('location')})",
                   "good", job_id)
        return True

    def llm_paused(self) -> bool:
        return time.monotonic() < self.llm_paused_until

    def verify(self, job_id: int, contacts: list[dict] | None = None) -> bool:
        """The one Gemini call per job: is it really relevant, a small/mid company in India, and which of the found
        addresses are right for an application? Saves the analysis; returns True if the job should be drafted."""
        with self._lock:
            job = self.db.get_job(job_id)
            if contacts is None:
                contacts = [r for r in self.db.get_recruiters(job_id) if r["email"]]
            self.status_text = f"Gemini check: {job['title']} @ {job['company']}"
            v: JobVerdict = self._gemini(verify_job, self.gemini, self.resume, job, self.s.candidate_experience,
                                         self.s.candidate_experience_months, self.s.target_roles, contacts[:5])
            a = v.model_dump() | {"model": self.gemini.last_model_used, "verified": True}
            self.db.save_analysis(job_id, a)
            if v.required_experience and v.required_experience != "Not stated":
                self.db.set_job_experience(job_id, v.required_experience,
                                           v.required_min_years if v.required_min_years is not None
                                           else job.get("min_years"))
            for c in v.emails:
                if not c.ok:
                    self.db.conn.execute("UPDATE recruiters SET kind='not_suitable', evidence=? WHERE job_id=? AND "
                                         "email=?", (f"Gemini: {c.reason}"[:300], job_id, c.email.strip().lower()))
            self.db.conn.commit()
            why = None
            if v.large_company and self.s.reject_large_companies:
                why = "large company / MNC (Gemini check)"
            elif not v.location_ok:
                why = "not in India (Gemini check)"
            elif not v.relevant or v.recommendation == "skip" or v.score < self.s.min_match_score:
                why = f"Gemini check: {v.score}/100, not relevant — {v.reasoning[:160]}"
            if why:
                self.db.set_job_status(job_id, dbm.FILTERED, why)
                self.event(f"Rejected by Gemini check: {job['title']} @ {job['company']} — {why}", "muted", job_id)
                return False
            self.db.set_job_status(job_id, dbm.PENDING, f"verified {v.score}/100")
            self.event(f"Verified {v.score}/100: {job['title']} @ {job['company']}", "good", job_id)
            return True

    def analyse(self, job_id: int) -> dict:
        """Dashboard 'Re-analyse': the Gemini check, with whatever contacts are known."""
        self.verify(job_id)
        return self.db.get_analysis(job_id)

    # ============================================================== contacts
    def _reuse_company_contacts(self, job: dict) -> int:
        """Copy email contacts already found for another job at the same company (saves searches)."""
        rows = self.db.conn.execute(
            """SELECT DISTINCT r.* FROM recruiters r JOIN jobs j ON j.id=r.job_id
               WHERE lower(j.company)=lower(?) AND j.id<>? AND r.email IS NOT NULL AND r.verification<>'user_provided'""",
            (job["company"], job["id"])).fetchall()
        for r in rows:
            self.db.add_recruiter(job["id"], email=r["email"], verification=r["verification"], source_url=r["source_url"],
                                  name=r["name"], designation=r["designation"], linkedin=r["linkedin"],
                                  evidence=r["evidence"], kind=r["kind"],
                                  domain_match=None if r["domain_match"] is None else bool(r["domain_match"]))
        return len(rows)

    def discover_contacts(self, job_id: int, deep: bool | None = None) -> list[dict]:
        """Quick search first; if no email is found, a deeper email-focused search (deep=None → automatic)."""
        recs = self._discover_contacts(job_id, deep=bool(deep))
        if deep is None and self.s.deep_email_search and not any(r["email"] for r in recs):
            recs = self._discover_contacts(job_id, deep=True)
        return recs

    def _discover_contacts(self, job_id: int, deep: bool) -> list[dict]:
        with self._lock:
            job = self.db.get_job(job_id)
            if self._reuse_company_contacts(job):
                self.event(f"Reused contacts already found for {job['company']}", "muted", job_id)
            # 1) emails printed in the job description itself
            for c in emails_in_text(job.get("description") or "", job.get("url") or ""):
                self.db.add_recruiter(job_id, email=c.email, verification="verified_on_page", source_url=c.source_url,
                                      designation="Contact in job posting", kind="job_post_contact",
                                      evidence=c.context.strip()[:300])
            # 2) web search for recruiters / HR / careers contacts
            self.status_text = (f"Deep email search: {job['company']}" if deep
                                else f"Searching recruiter contacts: {job['company']}")
            try:
                found, domain, _ = self.contacts.find(job["company"], job["title"],
                                                job.get("location") or "", job.get("url") or "",
                                                job.get("description") or "", job.get("company_domain"), deep)
            except (QuotaExhausted, GeminiBusy):
                raise
            except Exception as e:
                self.event(f"Contact search failed for {job['company']}: {e}", "warn", job_id)
                return self.db.get_recruiters(job_id)
            if domain and not job.get("company_domain"):
                self.db.conn.execute("UPDATE jobs SET company_domain=? WHERE id=?", (domain, job_id))
                self.db.conn.commit()
            for c in found:
                self.db.add_recruiter(job_id, email=c.email, verification=c.verification, source_url=c.source_url,
                                      name=c.name, designation=c.designation, linkedin=c.linkedin,
                                      evidence=c.evidence, kind=c.kind, domain_match=c.domain_match)
            recs = self.db.get_recruiters(job_id)
            dom = domain or job.get("company_domain")
            if deep and dom and not any(r["email"] for r in recs):
                recs = self._website_contacts(job_id, job, dom) or recs
            kind = "deep" if deep else "quick"
            if deep and not any(r["email"] for r in recs):
                found_dom = self._gemini_website(job)          # rules could not tell which site is theirs
                kind = "deep-site"
                if found_dom and found_dom != dom:
                    self.db.conn.execute("UPDATE jobs SET company_domain=? WHERE id=?", (found_dom, job_id))
                    self.db.conn.commit()
                    recs = self._website_contacts(job_id, job, found_dom) or recs
            n_email = sum(1 for r in recs if r["email"])
            self.db.conn.execute("UPDATE jobs SET contacts_searched=? WHERE id=?",
                                 (f"{kind} {dbm.now()}", job_id))
            self.db.conn.commit()
            self.event(f"{'Deep email search' if deep else 'Contacts'} for {job['company']}: {len(recs)} contacts, "
                       f"{n_email} with email", "good" if n_email else "info", job_id)
            return recs

    # kinds from a company website usable for a job application. General inboxes (info@, hello@) only as a last
    # resort: the recipient order puts careers / HR / jobs inboxes first.
    SITE_KINDS = {"careers_inbox": "careers_inbox", "recruiter": "recruiter", "founder": "founder",
                  "team_member": "team_member", "general_inbox": "general_inbox"}

    def _gemini_website(self, job: dict) -> str | None:
        """One light Gemini call: which search result is the company's own website? (limited per run)"""
        from .search.contacts import choose_company_site
        if self.site_llm_left <= 0 or self.llm_paused() or not job.get("company"):
            return None
        city = (job.get("location") or "").split(",")[0].strip()
        try:
            results = self.searx.search(f'"{job["company"]}" {city} official website')
        except SearxError as e:
            log.warning("%s", e)
            return None
        self.site_llm_left -= 1
        ctx = f"Hiring for '{job['title']}' in {job.get('location') or 'India'}. {(job.get('snippet') or '')[:300]}"
        try:
            dom = choose_company_site(self.gemini, job["company"], ctx, results)
        except GeminiBusy:
            self.llm_paused_until = time.monotonic() + 600
            return None
        except GeminiError as e:
            if "No Gemini model available" in str(e):
                self.llm_paused_until = float("inf")
            return None
        if dom:
            self.event(f"Website for {job['company']} (Gemini): {dom}", "muted", job["id"])
        return dom

    def _website_contacts(self, job_id: int, job: dict, domain: str) -> list[dict] | None:
        """Read careers / contact pages on the company's own site (no Gemini). Returns the updated contacts."""
        from .search.site_emails import crawl_site_emails
        try:
            emails, msg = crawl_site_emails(self.fetcher, domain, job["company"], max_pages=6)
        except Exception as e:                       # network trouble must not stop the search
            log.warning("Website crawl failed for %s: %s", domain, e)
            return None
        added = 0
        for e in emails:
            kind = self.SITE_KINDS.get(e.kind)
            if not kind:
                continue
            self.db.add_recruiter(job_id, email=e.email, verification="verified_on_page", source_url=e.page_url,
                                  name=e.name, designation=(e.role or kind.replace("_", " ").title())
                                  + " (company website)", evidence=e.context[:300], kind=kind, domain_match=True)
            added += 1
        self.event(f"Company website {domain} for {job['company']}: {msg}, {added} usable", "muted", job_id)
        return self.db.get_recruiters(job_id)

    def find_missing_emails(self, stop: threading.Event) -> tuple[int, int]:
        """Deep email search for every match that has no email contact yet, best matches first.
        Matches deep-searched in the last 7 days without success are skipped. Returns (searched, found)."""
        from datetime import datetime, timedelta
        retry_before = (datetime.now() - timedelta(days=7)).isoformat(timespec="seconds")

        def due(j: dict) -> bool:
            last = (self.db.get_job(j["id"]).get("contacts_searched") or "").split(" ")
            # "deep" (before the Gemini website step existed) is retried once; "deep-site" waits 7 days
            return not (last[0] == "deep-site" and len(last) > 1 and last[-1] >= retry_before)

        jobs = [j for j in self.db.list_jobs([dbm.PENDING])
                if not j["emails_found"] and due(j) and not self._drop_if_large(j)]
        searched = found = 0
        self.event(f"Email search started for {len(jobs)} matches without an email.")
        for j in jobs:
            if stop.is_set():
                break
            recs = self._discover_contacts(j["id"], deep=True)
            searched += 1
            if any(r["email"] for r in recs):
                found += 1
                self.auto_draft(j["id"])
        self.event(f"Email search finished: {searched} matches searched, emails found for {found}.",
                   "good" if found else "info")
        self.status_text = "idle"
        return searched, found

    def add_user_recruiter(self, job_id: int, email: str, name: str | None, source: str | None) -> int:
        job = self.db.get_job(job_id)
        if not job:
            raise ValueError("Job not found")
        if job["status"] == dbm.EMAILED:
            raise ValueError("This job has already been emailed.")
        if any(r["email"] and r["verification"] != USER_PROVIDED for r in self.db.get_recruiters(job_id)):
            raise ValueError("This job already has an email found by search; manual emails are only for jobs without one.")
        if not is_valid_email(email):
            raise ValueError(f"Not a valid email address: {email}")
        return self.db.add_recruiter(job_id, email=email.strip(), name=name or None, verification=USER_PROVIDED,
                                     source_url=source or "entered manually", designation="Recruiter (user provided)",
                                     kind="user_provided", evidence="Entered by you")

    @staticmethod
    def best_recipient(recs: list[dict]) -> dict | None:
        usable = [r for r in recs if r["email"] and r.get("kind") not in ("other_function", "not_suitable")]
        if not usable:
            return None
        # hr@ / careers@ / jobs@ and addresses printed in the posting first; info@-style inboxes only as last resort
        order = {"user_provided": 0, "job_post_contact": 1, "careers_inbox": 1, "hr_inbox": 1, "recruiter": 2,
                 "founder": 3, "team_member": 4, "general_inbox": 7}
        usable.sort(key=lambda r: (order.get(r.get("kind") or "", 6), r.get("domain_match") == 0,
                                   r["verification"] != "verified_on_page"))
        return usable[0]

    def _drop_if_large(self, job: dict) -> bool:
        if getattr(self.s, "reject_large_companies", True) and is_large_company(job["company"]):
            self.db.set_job_status(job["id"], dbm.FILTERED, "large company / MNC (apply on their careers site; "
                                                            "no cold email)")
            return True
        return False

    # ============================================================== email
    def auto_draft(self, job_id: int) -> dict | None:
        """Short-listed job with an email: one Gemini check (job + addresses), then the template draft."""
        if not self.s.auto_draft:
            return None
        e = self.db.latest_email_for_job(job_id)
        if e and e["status"] in ("draft", "sent", dbm.GMAIL_DRAFT):
            return e
        job = self.db.get_job(job_id)
        if job["status"] != dbm.PENDING:
            return None
        if self._drop_if_large(job):                 # e.g. short-listed before MNCs were rejected
            return None

        def usable() -> tuple[list[dict], dict | None]:
            recs = self.db.get_recruiters(job_id)
            ok = [r for r in recs if r["email"] and not self.duplicate_reason(job, r["email"])]
            return recs, self.best_recipient(ok)

        recs, rec = usable()
        if not rec:
            good = [r for r in recs if r["email"] and r.get("kind") not in ("other_function", "not_suitable")]
            if good:                                 # usable addresses exist but all were contacted recently
                self.event(f"Not drafted ({job['company']}): every contact was emailed in the last "
                           f"{self.s.duplicate_window_days} days", "muted", job_id)
            return None
        a = self.db.get_analysis(job_id)
        if not (a and a.get("verified")):
            if self.llm_paused():
                return None
            cands = [r for r in recs if r["email"] and r.get("kind") not in ("other_function", "not_suitable")]
            try:
                if not self.verify(job_id, cands):
                    return None
            except QuotaExhausted as ex:
                self.llm_paused_until = float("inf")
                self.event(f"Gemini quota used up: short-listed jobs wait for the next run ({ex})", "warn")
                return None
            except GeminiBusy as ex:
                self.llm_paused_until = time.monotonic() + 600
                self.event(f"Gemini busy: checks paused for 10 minutes ({ex})", "warn")
                return None
            recs, rec = usable()
            if not rec:
                self.event(f"Not drafted ({job['company']}): Gemini found no suitable email address", "muted", job_id)
                return None
        return self.draft_email(job_id, rec)

    def draft_email(self, job_id: int, recruiter: dict, attachment_key: str | None = None) -> dict:
        """Fill in the user's job-application template (no LLM)."""
        with self._lock:
            job = self.db.get_job(job_id)
            a = self.db.get_analysis(job_id) or {}
            key = attachment_key if attachment_key in self.resume.variants else a.get("best_resume")
            key = self.resume.pick(key, job["title"])               # the chosen version may be gone
            text = f"{job.get('snippet') or ''}\n{job.get('description') or ''}"
            matching = list(a.get("matching_skills") or [])
            matching = [k for k in skills_in(", ".join(matching) + "\n" + job["title"] + "\n" + text)
                        if k in self.resume_skills]
            skills = skills_line(matching, self.resume_skills, family_of(job["title"]))
            d = job_email(self.resume.profile, job["title"], job["company"], self.s.candidate_experience, skills,
                          recruiter.get("name"))
            prev = self.db.latest_email_for_job(job_id)
            if prev and prev["status"] == dbm.GMAIL_DRAFT:
                raise ValueError("This email is already in your Gmail Drafts — edit, send or delete it in Gmail.")
            if prev and prev["status"] == "draft":
                self.db.update_email(prev["id"], status="replaced")
            attachment = str(self.resume.variants[key].path)
            eid = self.db.save_email(job_id, recruiter["email"], recruiter.get("name"), d.subject, d.body, attachment,
                                     "template", d.attachment_filename)
            self.event(f"Email drafted for {job['title']} @ {job['company']} → {recruiter['email']}", "info", job_id)
            return self.db.get_email(eid)

    def edit_email(self, email_id: int, *, recipient: str, subject: str, body: str, attachment_key: str) -> dict:
        e = self.db.get_email(email_id)
        if not e or e["status"] != "draft":
            raise ValueError("Only drafts can be edited")
        if recipient.strip().lower() != e["recipient"]:
            raise ValueError("The recipient can't be changed. Write a new email from another contact instead.")
        if attachment_key not in self.resume.variants:
            raise ValueError(f"Unknown resume: {attachment_key}")
        if not subject.strip() or not body.strip():
            raise ValueError("Subject and body are required")
        self.db.update_email(email_id, recipient=recipient.strip().lower(), subject=subject.strip(), body=body.strip(),
                             attachment=str(self.resume.variants[attachment_key].path))
        return self.db.get_email(email_id)

    def duplicate_reason(self, job: dict, recipient: str) -> str | None:
        """Why emailing this recipient about this job would be a duplicate (sent emails and Gmail drafts count)."""
        dup = self.db.duplicate_send_reason(job["id"], recipient, job["company"], self.s.duplicate_window_days)
        if not dup:
            r = self.db.conn.execute(
                "SELECT e.id, s.name FROM startup_emails e JOIN startups s ON s.id=e.startup_id "
                f"WHERE e.status IN {dbm.CONTACTED_SQL} AND e.recipient=? "
                "AND COALESCE(e.sent_at, e.created_at)>=date('now', ?)",
                (recipient.lower(), f"-{self.s.duplicate_window_days} days")).fetchone()
            if r:
                dup = f"{recipient} was already emailed about {r['name']} (startup email #{r['id']})"
        return dup

    def send(self, email_id: int) -> SendResult:
        e = self.db.get_email(email_id)
        if not e:
            return SendResult(False, "Email not found")
        job = self.db.get_job(e["job_id"])
        if e["status"] == "sent":
            return SendResult(False, "This email was already sent.")
        if e["status"] == dbm.GMAIL_DRAFT:
            return SendResult(False, "This email is in your Gmail Drafts — send it from Gmail.")
        if e["status"] != "draft":
            return SendResult(False, f"Email is '{e['status']}', not a draft.")
        if not self.gmail or not self.gmail_ready:
            return SendResult(False, "Gmail is not authenticated — nothing sent. Run: python run.py --gmail-auth")
        dup = self.duplicate_reason(job, e["recipient"])
        if dup:
            return SendResult(False, f"Blocked duplicate: {dup}")
        if self.db.sent_today() >= self.s.daily_email_limit:
            return SendResult(False, f"Daily limit of {self.s.daily_email_limit} emails reached. Nothing sent.")
        att = resolve_attachment(e["attachment"], self.s.resumes_dir)
        if not att.exists():
            return SendResult(False, f"Attachment missing: {att}")
        self.db.update_email(email_id, status="approved")
        try:
            mid = self.gmail.send(e["recipient"], e["subject"], e["body"], att, e.get("attachment_filename"))
        except Exception as ex:
            log.exception("Send failed")
            self.db.update_email(email_id, status="draft", error=str(ex))
            return SendResult(False, f"Send failed: {ex}")
        self.db.update_email(email_id, status="sent", gmail_message_id=mid, sent_at=dbm.now(), error=None)
        self.db.set_job_status(job["id"], dbm.EMAILED, f"emailed {e['recipient']}")
        self.event(f"SENT: {job['title']} @ {job['company']} → {e['recipient']}", "good", job["id"])
        return SendResult(True, f"Sent to {e['recipient']} (Gmail id {mid}).")

    def skip(self, job_id: int, reason: str = "skipped by user") -> None:
        self.db.set_job_status(job_id, dbm.SKIPPED, reason)
        e = self.db.latest_email_for_job(job_id)
        if e and e["status"] == "draft":
            self.db.update_email(e["id"], status="skipped")

    def restore(self, job_id: int) -> None:
        self.db.set_job_status(job_id, dbm.PENDING, "restored by user")
