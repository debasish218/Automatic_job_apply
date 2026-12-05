from datetime import datetime, timedelta, timezone

from job_agent.search.contacts import ContactFinder, Source
from job_agent.search.fetch import is_data_broker, is_never_fetch
from job_agent.search.job_search import canonical_url, from_json_ld, is_stale, site_of


def test_site_detection_only_individual_postings():
    assert site_of("https://www.naukri.com/job-listings-ai-ml-engineer-ces-ltd-hyderabad-0-to-2-years-281026017123") == "naukri"
    assert site_of("https://in.linkedin.com/jobs/view/ai-engineer-at-aira-ai-4307650520") == "linkedin"
    assert site_of("https://www.foundit.in/job/ai-ml-engineer-acme-bengaluru-123") == "foundit"
    assert site_of("https://jobs.lever.co/acme/0f1e2d3c-4b5a-6978-8091-a2b3c4d5e6f7") == "lever"
    assert site_of("https://www.naukri.com/ai-jobs-in-hyderabad-secunderabad") is None          # listing page
    assert site_of("https://in.linkedin.com/jobs/machine-learning-engineer-jobs-bengaluru") is None


def test_canonical_url():
    assert canonical_url("https://in.linkedin.com/jobs/view/x-123?trk=abc") == "https://www.linkedin.com/jobs/view/x-123"
    assert canonical_url("https://in.indeed.com/viewjob?jk=abc&from=serp") == "https://in.indeed.com/viewjob?jk=abc"


def test_json_ld_mapping():
    ld = {"@type": "JobPosting", "title": "ML Engineer", "description": "<p>Build <b>models</b></p>",
          "hiringOrganization": {"name": "Acme AI", "sameAs": "https://acme.ai"},
          "jobLocation": [{"address": {"addressLocality": "Hyderabad", "addressCountry": "IN"}}],
          "experienceRequirements": {"monthsOfExperience": 24}, "datePosted": "2026-11-01"}
    c = from_json_ld(ld, "https://www.foundit.in/job/x-1", "foundit", "snip")
    assert c.posting.company == "Acme AI" and c.posting.location.startswith("Hyderabad")
    assert c.min_years == 2 and "Build" in c.posting.description and c.company_url == "https://acme.ai"


def test_stale_detection():
    old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    assert "older than" in is_stale(old, None, 45)
    assert "expired" in is_stale(None, "2020-01-01", 45)
    assert is_stale(datetime.now(timezone.utc).isoformat(), None, 45) is None
    assert is_stale("3 days ago", None, 45) is None


def test_never_fetch_lists():
    assert is_never_fetch("https://in.linkedin.com/in/someone")
    assert is_data_broker("https://rocketreach.co/acme-email-format")
    assert not is_never_fetch("https://www.foundit.in/job/x")


def _finder():
    return ContactFinder(searx=None, fetcher=None)


def test_select_keeps_only_company_addresses_ranked_careers_first():
    sources = [Source(0, "https://acme.ai/careers", "Careers", "", "Send CV to careers@acme.ai today", True),
               Source(1, "https://example.org/x", "Acme AI contact", "Write to info@acme.ai or bob@other.com"),
               Source(2, "https://blog.example/y", "Acme AI hiring", "Acme AI hiring ML engineers, share your resume "
                                                                    "at acmehr2026@gmail.com"),
               Source(3, "https://news.example/z", "Other", "Masked j***@acme.ai and privacy@acme.ai")]
    got = _finder()._select("Acme AI", sources, "acme.ai", "https://jobs.example/1")
    emails = [c.email for c in got]
    assert emails[0] == "careers@acme.ai" and emails[-1] == "info@acme.ai"       # info@ only as last resort
    assert "bob@other.com" not in emails and "privacy@acme.ai" not in emails
    assert "acmehr2026@gmail.com" in emails                    # free mail next to the company + a hiring phrase
    careers = got[0]
    assert careers.verification == "verified_on_page" and careers.domain_match is True
    assert next(c for c in got if c.email == "info@acme.ai").kind == "general_inbox"


def test_select_uses_posting_address_without_domain():
    sources = [Source(0, "https://jobs.example/1", "Job posting: ML Engineer", "", "Apply: talent@acmehiring.in", True)]
    got = _finder()._select("Acme AI", sources, None, "https://jobs.example/1")
    assert got and got[0].email == "talent@acmehiring.in" and got[0].kind == "job_post_contact"


def test_malformed_urls_do_not_crash():
    from job_agent.search.contacts import company_domain_from_url
    from job_agent.search.fetch import host_of
    assert host_of("http://[not-ipv6/careers") == ""
    assert company_domain_from_url("https://[broken") is None
    assert company_domain_from_url("https://www.zensar.com/careers") == "zensar.com"


def test_other_function_recruiter_flagged_and_not_auto_selected():
    from job_agent.pipeline import Pipeline
    sources = [Source(0, "https://in.linkedin.com/posts/arjun", "Arjun Goel on LinkedIn",
                      "CNH hiring CA Industrial Trainees - Accounting and Finance. mail at arjun.goel@cnh.com")]
    got = _finder()._select("CNH", sources, "cnh.com", "")
    assert got[0].kind == "other_function"
    recs = [{"email": got[0].email, "kind": got[0].kind, "domain_match": 1, "verification": "search_snippet"}]
    assert Pipeline.best_recipient(recs) is None
    recs[0]["kind"] = "not_suitable"                       # rejected by the Gemini check
    assert Pipeline.best_recipient(recs) is None
