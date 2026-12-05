"""Central configuration. Secrets come from .env and are never printed."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    gemini_api_key: str | None
    gemini_model: str = "gemini-3.5-flash"
    gemini_min_interval_sec: float = 4.0       # client-side throttle (free-tier friendly)
    min_match_score: int = 50                   # below this, no email is drafted
    daily_email_limit: int = 20                 # hard cap on emails sent per day
    duplicate_window_days: int = 30            # don't email same recipient+company again within N days

    candidate_experience: str = "1 year and 8 months"   # worked out from candidate_start by load_settings
    candidate_experience_months: int = 20
    candidate_start: str = "2025-03"            # first month of professional experience (CANDIDATE_START=YYYY-MM)
    max_required_years: float = 2.0             # jobs whose *minimum* exceeds this are filtered out

    target_roles: list[str] = field(default_factory=lambda: [
        "AI/ML Engineer", "Machine Learning Engineer", "MLOps Engineer",
        "Computer Vision Engineer", "Generative AI Engineer", "Agentic AI Engineer",
        "RAG Engineer", "Applied AI Engineer",
    ])
    preferred_locations: list[str] = field(default_factory=lambda: [
        "Hyderabad", "Bangalore", "Bengaluru", "Pune", "Noida", "Kolkata", "Chennai",
        "Mumbai", "Gurgaon", "Gurugram", "Delhi", "New Delhi", "Ahmedabad",
        "Thiruvananthapuram", "Kochi", "Coimbatore", "India",
    ])

    resumes_dir: Path = PROJECT_ROOT / "resumes"
    db_path: Path = PROJECT_ROOT / "data" / "jobs.db"
    cache_dir: Path = PROJECT_ROOT / "data" / "cache"
    log_dir: Path = PROJECT_ROOT / "logs"
    gmail_credentials: Path = PROJECT_ROOT / "credentials" / "credentials.json"
    gmail_token: Path = PROJECT_ROOT / "credentials" / "token.json"

    http_user_agent: str = "JobSearchAssistant/1.0 (personal, manual-run job search tool)"
    page_user_agent: str = "Mozilla/5.0 (compatible; JobSearchAssistant/1.0; personal job search)"

    searxng_url: str = "http://localhost:8888"
    search_min_interval_sec: float = 20.0       # engines block fast querying; keep this slow
    queries_per_pass: int = 12
    query_cooldown_hours: float = 24.0          # don't repeat the same query within this window
    max_posting_age_days: int = 45
    deep_email_search: bool = True              # extra email-focused searches when none found
    auto_draft: bool = True                     # draft an email automatically when a contact email is found
    min_keyword_score: int = 45                 # keyword relevance (no AI) needed before any Gemini call
    reject_large_companies: bool = True         # MNCs / large companies: no cold email (apply on their portal)
    web_port: int = 8765

    # Funded-startup outreach
    funding_window_days: int = 30               # only rounds announced within this many days
    funding_queries_per_scan: int = 8           # funding-news searches per "Find funded startups" run
    funding_max_articles: int = 12              # news articles read with Gemini per run (quota friendly)

    # Daily headless run (python run.py --daily, e.g. on GitHub Actions) and laptop data sync
    daily_run_minutes: int = 35                 # time budget for discovery/contacts/drafting in one daily run
    data_repo: Path | None = None               # git clone holding data/ (DATA_REPO_SYNC); None = no sync


def experience_wording(start: str, today: date | None = None) -> tuple[str, int]:
    """'2025-03' -> ('1 year and 9 months', 21) in December 2026. Counts whole months, start month included."""
    today = today or date.today()
    y, m = (int(x) for x in start.split("-")[:2])
    months = max(0, (today.year - y) * 12 + today.month - m)
    years, rest = divmod(months, 12)
    parts = []
    if years:
        parts.append(f"{years} year" + ("s" if years > 1 else ""))
    if rest or not years:
        parts.append(f"{rest} month" + ("s" if rest != 1 else ""))
    return " and ".join(parts), months


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or PROJECT_ROOT / ".env")
    s = Settings(gemini_api_key=os.getenv("GEMINI_API_KEY") or None)
    s.gemini_model = os.getenv("GEMINI_MODEL", s.gemini_model)
    s.gemini_min_interval_sec = _float("GEMINI_MIN_INTERVAL_SEC", s.gemini_min_interval_sec)
    s.min_match_score = _int("MIN_MATCH_SCORE", s.min_match_score)
    s.daily_email_limit = _int("DAILY_EMAIL_LIMIT", s.daily_email_limit)
    s.searxng_url = os.getenv("SEARXNG_URL", s.searxng_url)
    s.search_min_interval_sec = _float("SEARCH_MIN_INTERVAL_SEC", s.search_min_interval_sec)
    s.queries_per_pass = _int("QUERIES_PER_PASS", s.queries_per_pass)
    s.web_port = _int("WEB_PORT", s.web_port)
    s.funding_window_days = _int("FUNDING_WINDOW_DAYS", s.funding_window_days)
    s.daily_run_minutes = _int("DAILY_RUN_MINUTES", s.daily_run_minutes)
    s.min_keyword_score = _int("MIN_KEYWORD_SCORE", s.min_keyword_score)
    s.candidate_start = os.getenv("CANDIDATE_START", s.candidate_start)
    try:
        s.candidate_experience, s.candidate_experience_months = experience_wording(s.candidate_start)
    except ValueError:
        pass                                    # malformed CANDIDATE_START: keep the defaults
    if os.getenv("DATA_DIR"):                   # e.g. a private data repo: <clone>/data
        data_dir = Path(os.environ["DATA_DIR"]).expanduser().resolve()
        s.db_path, s.cache_dir = data_dir / "jobs.db", data_dir / "cache"
    if os.getenv("RESUMES_DIR"):
        s.resumes_dir = Path(os.environ["RESUMES_DIR"]).expanduser().resolve()
    if os.getenv("JOB_AGENT_DB"):
        s.db_path = Path(os.environ["JOB_AGENT_DB"])
    sync = (os.getenv("DATA_REPO_SYNC") or "").strip()
    if sync and sync.lower() not in ("0", "false", "no"):
        # "1" = the git repository that contains the data directory; otherwise a path inside the clone
        s.data_repo = s.db_path.parent if sync.lower() in ("1", "true", "yes") else Path(sync).expanduser().resolve()
    for d in (s.db_path.parent, s.cache_dir, s.log_dir, s.gmail_credentials.parent):
        d.mkdir(parents=True, exist_ok=True)
    return s
