"""Keyword-first flow: rules decide what is worth a look, one Gemini check per draft, template emails."""
from datetime import date
from types import SimpleNamespace

from job_agent import db as dbm
from job_agent.config import Settings, experience_wording
from job_agent.filters import entry_level_reason
from job_agent.keywords import is_large_company, keyword_match, skills_in
from job_agent.matcher import EmailCheck, JobVerdict
from job_agent.search.funding import company_from_headline
from job_agent.search.job_search import parse_search_row
from job_agent.templates import job_email, skills_line, startup_email

RESUME_SKILLS = set(skills_in("Python PyTorch OpenCV YOLOX object detection computer vision RAG LangChain LLMs "
                              "FastAPI Docker AWS deep learning real-time video inference"))
PROFILE = SimpleNamespace(name="Asha Rao", linkedin="https://www.linkedin.com/in/example", phone="+91 90000 00000",
                          email="asha@example.com", github="https://github.com/example")


def test_experience_wording_from_start_month():
    assert experience_wording("2025-03", date(2026, 12, 5)) == ("1 year and 9 months", 21)
    assert experience_wording("2025-03", date(2027, 3, 1)) == ("2 years", 24)


def test_large_companies_detected_by_name():
    for n in ("Infosys Limited", "LTIMindtree", "Tata Consultancy Services", "Accenture Strategy", "Optum India",
              "Persistent Systems", "Tech Mahindra", "GE Vernova"):
        assert is_large_company(n), n
    for n in ("Eigenstate AI", "Kuku FM", "Dusker AI", "Intellect AI Labs", "Metaforms"):
        assert not is_large_company(n), n


def test_keyword_match_title_and_skills():
    jd = ("We build computer vision for retail. You will train YOLO object detection models in PyTorch, use OpenCV "
          "for real-time video inference and deploy with FastAPI and Docker on AWS. " * 3)
    good = keyword_match("Computer Vision Engineer", jd, RESUME_SKILLS)
    assert good.score >= 80 and "YOLO" in good.matching
    off = keyword_match("Power BI Developer", "Dashboards in Power BI and Excel, SQL reporting. " * 20, RESUME_SKILLS)
    assert off.score < 45
    snippet = keyword_match("AI/ML Engineer", "Apply for AI/ML Engineer at Acme in Pune.", RESUME_SKILLS)
    assert snippet.score >= 45                              # judged on the title when only a snippet is known


def test_years_in_title():
    from job_agent.filters import title_min_years
    assert title_min_years("AI / ML Engineer (Large Language Models, 5-7 yrs)") == 5
    assert title_min_years("ML Engineer 2+ years") == 2
    assert title_min_years("Computer Vision Engineer") is None


def test_entry_level_detection():
    assert entry_level_reason("Acme is hiring an AI Engineer with 0 - 1 Years of Experience in Pune")
    assert entry_level_reason("Freshers can apply")
    assert entry_level_reason("Experience: 1-3 years. Full-time Entry level role.") is None
    assert entry_level_reason("0-2 years of experience") is None


def test_search_rows_parsed_without_llm():
    assert parse_search_row("AI/ML Engineer at Eigenstate AI — Bengaluru | LinkedIn", "")[:2] == \
        ("AI/ML Engineer", "Eigenstate AI")
    assert parse_search_row("x", "Nov 4, 2026 · Apply for ML Engineer at Acme Labs in Pune, India. Full-time")[1:] == \
        ("Acme Labs", "Pune, India")
    assert parse_search_row("AI/ML Engineer with 0 - 1 Years of Experience at Exl in Noida ...", "")[1:] == \
        ("Exl", "Noida")
    assert parse_search_row("Machine Learning Engineer with 2 - 4 Years of Experience at ...", "")[1] == ""


def test_funding_headlines():
    assert company_from_headline("Exclusive: Bengaluru-based healthtech startup Qure.ai secures $5M Series A") == \
        "Qure.ai"
    assert company_from_headline("Away AI raises $1.1 Mn seed round led by IndiaQuotient") == "Away AI"
    assert company_from_headline("Indian startup funding nosedives 47.5% to $678 Mn in October") is None


def test_templates_follow_the_users_wording():
    skills = skills_line(["Computer Vision", "YOLO", "OpenCV", "Python", "RAG"], RESUME_SKILLS, "vision")
    assert "Kubernetes" not in skills and skills.endswith("RAG-based applications")
    d = job_email(PROFILE, "ML Engineer", "Acme", "1 year and 9 months", skills, None)
    assert d.body.startswith("Hi Hiring Team,\n\nI came across the ML Engineer opening at Acme")
    assert "I have 1 year and 9 months of experience in AI/ML" in d.body
    assert d.body.endswith("Best regards,\nAsha Rao\nhttps://github.com/example\n+91 90000 00000")
    s = startup_email(PROFILE, "NovaVision", "seed", "1 year and 9 months", skills, "Ravi Kumar")
    assert s.body.startswith("Hi Ravi,\n\nI recently came across the news about NovaVision's seed funding.")
    assert "[" not in d.body + s.body                       # no placeholders left


class FakeGemini:
    last_model_used = "fake-model"

    def __init__(self, verdict):
        self.verdict, self.calls = verdict, 0

    def generate_json(self, prompt, schema, **kw):
        self.calls += 1
        return self.verdict


def _verdict(**kw):
    base = dict(score=82, matching_skills=["Computer Vision", "YOLO"], missing_skills=[],
                required_experience="1-3 years", required_min_years=1, experience_comparison="ok",
                experience_gap=False, relevance="high", recommendation="apply", reasoning="fits",
                best_resume="cv.pdf", company_highlights=[], relevant=True, large_company=False, location_ok=True,
                emails=[EmailCheck(email="careers@acme.ai", ok=True, reason="careers inbox"),
                        EmailCheck(email="info@acme.ai", ok=True, reason="general inbox")])
    base.update(kw)
    return JobVerdict(**base)


def _pipeline(tmp_path, verdict, monkeypatch):
    from job_agent.pipeline import Pipeline
    from job_agent.resume import ResumeBundle, ResumeVariant
    tmp_path.mkdir(parents=True, exist_ok=True)
    pdf = tmp_path / "cv.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    resume = ResumeBundle(profile=SimpleNamespace(**vars(PROFILE)),
                          variants={"cv.pdf": ResumeVariant("cv.pdf", pdf, "Computer Vision YOLO OpenCV Python RAG")})
    resume.variant_summary = lambda: "cv.pdf"
    monkeypatch.setattr("job_agent.matcher.profile_for_prompt", lambda p: "{}")
    d = dbm.Database(tmp_path / "t.db")
    g = FakeGemini(verdict)
    p = Pipeline(Settings(gemini_api_key=None), gemini=g, resume=resume, db=d, searx=None, fetcher=None, gmail=None)
    jid, _ = d.upsert_job(dict(source="search:x", external_id="u1", company="Acme AI", title="Computer Vision Engineer",
                               location="Pune", url="https://x", description="YOLO OpenCV computer vision"))
    assert p.keyword_analyse(jid)
    d.add_recruiter(jid, email="info@acme.ai", verification="verified_on_page", source_url="https://acme.ai",
                    kind="general_inbox")
    d.add_recruiter(jid, email="careers@acme.ai", verification="verified_on_page", source_url="https://acme.ai",
                    kind="careers_inbox")
    return p, d, g, jid


def test_one_gemini_check_then_template_draft_to_careers_inbox(tmp_path, monkeypatch):
    p, d, g, jid = _pipeline(tmp_path, _verdict(), monkeypatch)
    e = p.auto_draft(jid)
    assert g.calls == 1 and e["recipient"] == "careers@acme.ai" and e["model"] == "template"
    assert "Computer Vision" in e["body"] and d.get_analysis(jid)["verified"]
    p.auto_draft(jid)
    assert g.calls == 1                                      # never checked twice


def test_gemini_rejects_job_or_address(tmp_path, monkeypatch):
    p, d, g, jid = _pipeline(tmp_path, _verdict(large_company=True), monkeypatch)
    assert p.auto_draft(jid) is None and d.get_job(jid)["status"] == dbm.FILTERED
    p, d, g, jid = _pipeline(tmp_path / "b", _verdict(emails=[EmailCheck(email="careers@acme.ai", ok=False,
                                                                         reason="agency")]), monkeypatch)
    assert p.auto_draft(jid)["recipient"] == "info@acme.ai"           # fallback to the remaining good address


def test_gemini_down_keeps_job_for_next_run(tmp_path, monkeypatch):
    from job_agent.pipeline import QuotaExhausted
    p, d, g, jid = _pipeline(tmp_path, _verdict(), monkeypatch)

    def out(*a, **k):
        raise QuotaExhausted("no model")
    g.generate_json = out
    assert p.auto_draft(jid) is None and p.llm_paused()
    assert d.get_job(jid)["status"] == dbm.PENDING and not d.get_analysis(jid)["verified"]


def test_legal_page_contacts_skipped():
    from job_agent.search.contacts import ContactFinder, Source
    from job_agent.search.site_emails import classify_site_email
    assert classify_site_email("anuj@acme.ai", "acme.ai", "https://www.acme.ai/legal/terms-and-conditions",
                               "Data Protection Officer: anuj@acme.ai") is None
    src = [Source(0, "https://acme.ai/privacy", "Privacy", "", "Grievance Officer: ravi@acme.ai", True)]
    assert ContactFinder(None, None)._select("Acme AI", src, "acme.ai", "") == []


def test_business_inboxes_never_used():
    from job_agent.recruiter import classify_startup
    for e in ("partnerships@soket.example", "sales@x.ai", "bd@x.ai", "enterprise@x.ai"):
        assert classify_startup(e) is None, e
    assert classify_startup("info@x.ai") == "general_inbox"
    assert classify_startup("careers@x.ai") == "careers_inbox"


def test_job_titles_cleaned_for_the_email():
    from job_agent.templates import clean_job_title as c
    assert c("Generative AI Engineer Mumbai Andheri East 12Pm To 9Pm 5 days WFO") == "Generative AI Engineer"
    assert c("AI / ML Engineer (Large Language Models, 5-7 yrs)") == "AI / ML Engineer"
    assert c("Machine Learning Engineer - Bangalore") == "Machine Learning Engineer"
    assert c("Computer Vision Engineer") == "Computer Vision Engineer"
    assert c("ML Engineer, Hyderabad - Hybrid") == "ML Engineer"


def test_same_name_companies_rejected_without_known_domain():
    from job_agent.search.contacts import email_domain_is_company as ok
    assert ok("Sia", "sia.ai") and ok("Acme Labs", "acmeai.com") and ok("StarZen", "starzen.in")
    assert not ok("Sia", "siasgroupco.com") and not ok("Sia", "sia-partners.com")
    assert not ok("iShare Inc.", "isharehr.com") and not ok("Agam Capital India", "agam.com")


def _res(url, title="", snippet=""):
    return SimpleNamespace(url=url, title=title, snippet=snippet)


def test_gemini_website_choice_must_be_a_result():
    from job_agent.search.contacts import _SiteChoice, choose_company_site
    results = [_res("https://www.linkedin.com/company/sia"), _res("https://sia.ai/about", "Sia — AI for retail"),
               _res("https://siasgroupco.com", "SIAS Group UAE")]

    class G:
        def __init__(self, d, conf="high"):
            self.out = _SiteChoice(domain=d, confidence=conf)

        def generate_json(self, *a, **k):
            return self.out
    assert choose_company_site(G("sia.ai"), "Sia", "GenAI engineer, Mumbai", results) == "sia.ai"
    assert choose_company_site(G("www.sia.ai"), "Sia", "", results) == "sia.ai"
    assert choose_company_site(G("sia-invented.com"), "Sia", "", results) is None      # not among the results
    assert choose_company_site(G("linkedin.com"), "Sia", "", results) is None          # never a directory site
    assert choose_company_site(G("sia.ai", "low"), "Sia", "", results) is None


def test_roundup_read_by_gemini_when_rules_cannot(monkeypatch, tmp_path):
    import job_agent.startups as stm
    from job_agent.search.funding import Deal, DealCandidate
    calls = []

    def fake_extract(gemini, fetcher, r):
        calls.append(r.url)
        d = Deal(company="NovaVision", website="", description="computer vision for retail", sector="AI",
                 is_ai_related=True, funding_round="seed", amount="$2M", funding_date="", investors=[], hq_city="Pune",
                 hq_country="India", founded_year="", founders=[], india_presence="", hires_from_india_evidence="",
                 use_of_funds="", evidence_quote="NovaVision raised $2M")
        return [DealCandidate(d, r.url, r.title, "Funding Galore: NovaVision raised $2M seed", None)], "fetched"
    monkeypatch.setattr(stm, "extract_deals", fake_extract)
    monkeypatch.setattr(stm, "deals_by_rules", lambda f, r: ([], "roundup_skipped"))
    seen = []
    p = SimpleNamespace(
        s=Settings(gemini_api_key=None), db=dbm.Database(tmp_path / "t.db"), gemini=None, fetcher=None,
        searx=SimpleNamespace(search=lambda q, **k: [_res(f"https://inc42.example/{q[:5]}",
                                                         "Funding Galore: 12 Indian startups raised funding")]),
        llm_paused=lambda: False, _lock=__import__("threading").RLock(), status_text="",
        event=lambda *a, **k: None, _gemini=lambda fn, *a, **k: fn(*a, **k), llm_paused_until=0.0)
    sp = stm.StartupPipeline(p)
    sp._handle_deal = lambda c, rep: seen.append(c.deal.company)
    sp._resume_unfinished = lambda stop: None
    sp.scan(__import__("threading").Event())
    assert 1 <= len(calls) <= 6 and "NovaVision" in seen


def test_gmail_reconnects_once_after_broken_pipe(tmp_path):
    from job_agent.gmail_client import GmailClient
    g = GmailClient(tmp_path / "c.json", tmp_path / "t.json")
    calls = []

    class Req:
        def execute(self):
            calls.append(1)
            if len(calls) == 1:
                raise BrokenPipeError(32, "Broken pipe")
            return {"id": "ok"}

    g._service = object()
    g._ready = lambda: setattr(g, "_service", g._service or object())
    assert g._retry(lambda: Req()) == {"id": "ok"}
    assert len(calls) == 2


def test_search_stops_when_every_engine_refuses(monkeypatch):
    import threading
    from types import SimpleNamespace
    from job_agent.pipeline import Pipeline

    class Searx:
        last_unresponsive = {"google": "access denied", "bing": "access denied", "brave": "too many requests",
                             "duckduckgo": "CAPTCHA"}
        n = 0

        def search(self, q, time_range=None):
            Searx.n += 1
            return []

    events = []
    p = Pipeline.__new__(Pipeline)
    p.searx = Searx()
    p.search_blocked = {}
    p.queries = [f"q{i}" for i in range(20)]
    p.s = SimpleNamespace(query_cooldown_hours=24, queries_per_pass=20)
    p.db = SimpleNamespace(due_queries=lambda qs, h, n: qs, record_query=lambda *a: None)
    p.resume_unfinished = lambda stop: None
    p.event = lambda m, *a: events.append(m)
    p.run_pass(threading.Event())
    assert Searx.n == 4 and p.search_blocked
    assert any("refusing" in e for e in events)
