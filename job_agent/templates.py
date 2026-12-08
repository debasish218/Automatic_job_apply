"""The user's two short email templates, filled in by code (no LLM).

1. Job application  — a specific opening at a small / mid-size company.
2. Funded startup   — no opening; congratulates on the funding and asks about openings.
"""
from __future__ import annotations

import re

from .email_writer import EmailDraft, _slug, safe_filename
from .keywords import pretty_list

# Shown in this order when the job (or startup) and the resume both mention them; the most telling skills first.
SKILL_ORDER = [
    "Computer Vision", "YOLO", "OpenCV", "Object Detection", "Image Segmentation", "Video Analytics",
    "Generative AI", "LLMs", "RAG", "LangChain", "LangGraph", "Agentic AI", "Vector Databases", "Embeddings",
    "Prompt Engineering", "PyTorch", "Deep Learning", "Transformers", "Hugging Face", "Inference Optimization",
    "TensorRT", "ONNX", "MLflow", "MLOps", "FastAPI", "Docker", "AWS", "Machine Learning", "Python",
]
# Phrases that read naturally in a sentence (the user's own wording where it exists).
PHRASE = {
    "Video Analytics": "real-time video inference",
    "RAG": "RAG-based applications",
    "LLMs": "LLM applications",
    "Agentic AI": "agentic AI",
    "Inference Optimization": "inference optimization",
    "Vector Databases": "vector databases",
    "Embeddings": "embeddings and semantic search",
    "Prompt Engineering": "prompt engineering",
    "Deep Learning": "deep learning",
    "Object Detection": "object detection",
    "Image Segmentation": "image segmentation",
}
DEFAULT_SKILLS = {          # when a job names too few skills: the resume version's own headline skills
    "vision": ["Computer Vision", "YOLO", "OpenCV", "Python", "Video Analytics", "RAG"],
    "genai": ["Generative AI", "LLMs", "RAG", "LangChain", "Python", "Computer Vision"],
    "ml": ["Machine Learning", "Computer Vision", "PyTorch", "Python", "RAG"],
}


def skills_line(matching: list[str], resume_skills: set[str], family: str | None, n: int = 5) -> str:
    """'Computer Vision, YOLO, OpenCV, Python and RAG-based applications' — only skills in the resume."""
    picked = [k for k in SKILL_ORDER if k in matching and k in resume_skills]
    picked += [k for k in matching if k in resume_skills and k not in picked]
    for k in DEFAULT_SKILLS.get(family or "ml", DEFAULT_SKILLS["ml"]):
        if len(picked) >= 4:
            break
        if k in resume_skills and k not in picked:
            picked.append(k)
    picked = picked[:n]
    # "Python" reads best near the end, like the user's own sentence
    if "Python" in picked and len(picked) > 2:
        picked.remove("Python")
        picked.insert(len(picked) - 1, "Python")
    return pretty_list([PHRASE.get(k, k) for k in picked])


_CITY = (r"mumbai|andheri( east| west)?|bengaluru|bangalore|hyderabad|pune|chennai|noida|gurgaon|gurugram|delhi|"
         r"new delhi|kolkata|ahmedabad|kochi|jaipur|indore|chandigarh|coimbatore|india|remote|onsite|on-site|hybrid")
_TITLE_NOISE = [
    re.compile(r"\s*[(\[][^)\]]*[)\]]"),                                       # (5-7 yrs), [Remote], (Contract)
    re.compile(r"\s*[-–|,/]\s*(" + _CITY + r")\b.*$", re.I),                     # " - Bangalore", ", Pune"
    re.compile(r"\b\d{1,2}\s*(am|pm)\b.*$", re.I),                                # shift timings and after
    re.compile(r"\b\d\s*days?\b.*$", re.I),                                       # "5 days WFO"
    re.compile(r"\b(wfo|wfh|work from (office|home)|immediate joiners?|urgent(ly)? hiring|hiring)\b.*$", re.I),
    re.compile(r"\s+(" + _CITY + r")(\s+(" + _CITY + r"))*\s*$", re.I),            # trailing city names
    re.compile(r"\b\d+\s*(?:-|to|–)?\s*\d*\s*\+?\s*(years?|yrs?)\b.*$", re.I),     # "2-4 years"
]


def clean_job_title(title: str) -> str:
    """'Generative AI Engineer Mumbai Andheri East 12Pm To 9Pm 5 days WFO' -> 'Generative AI Engineer'"""
    t = " ".join((title or "").split())
    for rx in _TITLE_NOISE:
        new = rx.sub("", t).strip(" -–|,/:")
        if len(new) >= 4:
            t = new
    return t or title


def first_name(name: str | None) -> str | None:
    w = re.sub(r"^(mr|ms|mrs|dr)\.?\s+", "", (name or "").strip(), flags=re.I).split()
    return w[0].capitalize() if w and w[0].isalpha() and len(w[0]) > 1 else None


def signature(profile) -> str:
    """Name, GitHub link, phone number (the user's choice; no LinkedIn)."""
    return "\n".join(x.strip() for x in (profile.name, profile.github, profile.phone) if x and x.strip())


def job_email(profile, title: str, company: str, experience: str, skills: str,
              recipient_name: str | None) -> EmailDraft:
    hi = first_name(recipient_name) or "Hiring Team"
    title = clean_job_title(title)
    body = (f"Hi {hi},\n\n"
            f"I came across the {title} opening at {company} and would like to apply for the position.\n\n"
            f"I have {experience} of experience in AI/ML, working primarily with {skills}.\n\n"
            f"I've attached my resume for your consideration. I'd appreciate the opportunity to discuss how my "
            f"experience aligns with the role.\n\n"
            f"Thank you for your time.\n\n"
            f"Best regards,\n{signature(profile)}")
    return EmailDraft(subject=f"Application for {title} – {profile.name}", body=body,
                      attachment_filename=safe_filename("", profile.name, title))


ROUND_WORDS = {"pre-seed": "pre-seed", "seed": "seed", "pre-series a": "pre-Series A", "series a": "Series A"}


def startup_email(profile, company: str, funding_round: str | None, experience: str, skills: str,
                  recipient_name: str | None) -> EmailDraft:
    hi = first_name(recipient_name) or f"{company} Team"
    rnd = ROUND_WORDS.get((funding_round or "").lower())
    news = f"{company}'s {rnd} funding" if rnd else f"{company}'s funding and growth"
    body = (f"Hi {hi},\n\n"
            f"I recently came across the news about {news}. Congratulations to the team!\n\n"
            f"I'm an AI/ML Engineer with {experience} of experience in {skills}.\n\n"
            f"I'd love to explore opportunities to contribute to your engineering team. Please let me know if there "
            f"are any current or upcoming openings relevant to my experience.\n\n"
            f"I've attached my resume for your reference.\n\n"
            f"Thank you for your time.\n\n"
            f"Best regards,\n{signature(profile)}")
    return EmailDraft(subject=f"AI/ML Engineer interested in joining {company} – {profile.name}", body=body,
                      attachment_filename=f"{_slug(profile.name)}_AI_ML_Engineer_Resume.pdf")
