# AI Job Search & Application Assistant

A manually started, human-in-the-loop assistant with a **web dashboard**. It searches job sites through a
self-hosted **SearXNG** instance, short-lists postings with keyword rules (no AI), looks for published
recruiter / HR contacts (with evidence), lets **Gemini** double-check each short-listed job once, fills in a short
email template, and sends **only** what you approve.

![Dashboard — ranked matches](docs/screenshots/dashboard-matches.png)

*Matches ranked by resume fit, with experience requirement, source site, contacts found and status.*





![Job details — match analysis and contacts](docs/screenshots/job-details.png)

*Job panel: Gemini match analysis (matching / missing skills, experience comparison, reasoning) and
recruiter contacts with verification badges and sources (personal data blurred in this screenshot).*

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env          # put your GEMINI_API_KEY in .env
mkdir -p resumes              # put your resume PDF(s) here (git-ignored)
docker compose up -d          # local SearXNG on 127.0.0.1:8888 (the app also starts it on demand)
```

Gmail (one time): see *Gmail setup* below, then `.venv/bin/python run.py --gmail-auth`.

## Run

```bash
.venv/bin/python run.py                 # startup checks, then opens http://127.0.0.1:8765
.venv/bin/python run.py --check-search  # verify SearXNG
.venv/bin/python run.py --stats         # tracking DB summary
```

Startup: Gemini connectivity test (stops with the exact error if no Gemini model works — never switches
provider) → resume analysis (cached) → Gmail status → SearXNG status → dashboard.

### Dashboard
* **Start discovery / Stop** — runs search passes in the background while the app is open; Stop halts it.
* **Ready to send** — matches with a drafted email. **All matches** — includes jobs still needing a contact.
* Job panel: posting link, match score, matching/missing skills, experience comparison, contacts with
  **verification badge, source link and evidence quote**, editable email (recipient, subject, body, resume).
* **Review & send…** opens a confirmation showing recipient, recruiter, role, subject, full body and the
  attachment. Nothing is sent until you press **Approve & send** there. Duplicate sends and the daily limit
  (`DAILY_EMAIL_LIMIT`, default 20) are blocked server-side.
* **Activity** — live log, plus Gemini model availability / quota.

## How discovery works
1. Rotating search queries (target roles × experience × Indian cities × job sites: Naukri, LinkedIn, Foundit,
   Hirist, Indeed, Cutshort, Wellfound, Instahyre, iimjobs, company ATS pages) via SearXNG, ~1 query per 20 s
   (search engines block fast automated querying). Each query is not repeated within 24 h.
2. Only individual posting URLs are kept. Pages are fetched only where robots.txt allows (LinkedIn is never
   fetched — snippet only). Structured `JobPosting` data is used when present; otherwise title, company and
   location are read from the search result's fixed patterns (no AI).
3. Filters (reason recorded): India, AI/ML title, not senior, minimum experience ≤ 2 years, not entry-level,
   not stale/closed, and **not a large company / MNC** (Infosys, LTIMindtree, Accenture…: apply on their portals).
4. Keyword match (no AI): the job's AI/ML skills vs. your resumes' skills → score 0–100; below `MIN_KEYWORD_SCORE`
   (default 45) the job is dropped. The best resume version is chosen by title and skills.
5. Email search (no AI): careers@ / hr@ / jobs@ and addresses printed in the posting first, then people at the
   company, and general inboxes such as info@ only as a last resort.
6. Only for short-listed jobs **with an email**: one Gemini check of the job (relevance, experience, company size,
   India) and of the found addresses. If it passes, the email template is filled in.

### Experience rules (enforced in code)
| Job asks for | Result |
|---|---|
| 1+ yrs, 1–3, 1–4, 1–any · 0–2 or more · 2+ yrs | kept (2+ yrs: email addresses the gap honestly) |
| 0–1 yr, fresher, entry level, graduate | skipped, unless a strong employer — then kept with score capped at 60 |
| 3+ yrs, internships, trainee roles | skipped |

### Emails
* Two short templates filled in by code (`job_agent/templates.py`): a job application, and a note to a funded
  startup. Experience is worked out from `CANDIDATE_START` (YYYY-MM); the skills line lists the skills both the
  job and your resume mention.
* Resume attached with a professional name, e.g. `Firstname_Lastname_AI_ML_Engineer_Resume.pdf`.
* Achievements are only described as the resume states them (no tools/causes added).

### Contacts you add yourself
* Jobs with no email found show **+ Add email**: enter a recruiter address you found, and Gemini drafts the email.
* For jobs where search found an email, the recipient is locked (server-enforced) — pick another found contact
  with **Write email** to change it.
* **Find emails for matches without one** runs a deeper email-focused search (hiring posts, "send your CV to…",
  company careers/contact pages) for every match lacking an email. Recruiters shown hiring for an unrelated
  function (e.g. finance) are flagged and never auto-selected.

### Funded startups (separate list)
The **Funded startups** tab lists AI startups that raised **pre-seed, seed or Series A in the last 30 days**
(`FUNDING_WINDOW_DAYS`), so you can email them before they post jobs. Press **Find funded startups**:
1. Funding-news searches via SearXNG (Inc42, Entrackr, YourStory, VCCircle, ET, Moneycontrol, …), past month only.
2. The deal is read from the headline and article with rules (company, round, amount, city, founders, investors);
   round-up articles are skipped. Gemini checks the facts once the startup has an email address.
3. Rules enforced in code: allowed rounds, date within the window, AI/ML related, and location —
   **Indian companies** (or companies with a team in India) are preferred; **Japan / UAE** companies are kept only
   when the source shows they hire from India; other countries are excluded.
4. Keyword fit (AI product, your skills, India, hiring plans); then contact search (careers inboxes, founders,
   general inboxes last).
5. One Gemini check (facts, fit, addresses) → funded-startup template → you review and send.

Clicking a startup shows origin, funding date, round, amount, investors, founders, the news evidence and sources,
the fit analysis, contacts and the email. The daily send limit and duplicate checks are shared with job emails.

### Daily cloud run (laptop off, drafts in Gmail)
`python run.py --daily` runs once without the dashboard: it syncs Gmail drafts you sent or deleted, searches jobs
and funded startups, puts the best emails (up to the daily limit) into your **Gmail Drafts** and emails you a
summary. It never sends to recruiters — you press Send in Gmail. Scheduled for free on GitHub Actions from a
private data repo; the laptop dashboard can sync the same database. Setup: [docs/DAILY_CLOUD_RUN.md](docs/DAILY_CLOUD_RUN.md).

### Contact policy
Emails are kept only if they appear **verbatim** in the cited source (checked in code). Data-broker sites
are excluded, masked/pattern addresses rejected, nothing is guessed. Labels: *Verified on page*, *Seen in
search result*, *LinkedIn search result* (name/profile, no email), *Added by you*.

### Gemini free-tier quotas
Each Gemini model has its own small daily free quota. Work is spread over a pool of Gemini models
and Gemini is used only for the final check of short-listed jobs that have an email, to read funding
round-up articles (up to 6 per run) and to pick a company's own website when the rules cannot (up to 15 per run). When all models are
exhausted, discovery and email search continue; the checks and drafts wait for the next run.

## Gmail setup (one time)
1. Google Cloud Console → enable **Gmail API**; OAuth consent screen → add your address as a **Test user**.
2. Credentials → OAuth client ID → **Desktop app** → save JSON as `credentials/credentials.json`.
3. `.venv/bin/python run.py --gmail-auth` and tick **Send email on your behalf**.

## Tests
```bash
.venv/bin/python -m pytest
```
