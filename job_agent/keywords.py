"""Keyword relevance without any LLM: which AI/ML skills a job (or startup) asks for, how many of them the resume
has, which resume version fits best, and whether the employer is a large company / MNC.

Gemini is used only later, to double-check the short list of jobs that also have a usable email address.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .filters import RELEVANT_TITLE_RE

# canonical skill -> pattern. Order matters only for display (most specific first within a family).
SKILLS: dict[str, str] = {
    # computer vision
    "Computer Vision": r"computer[- ]vision|\bcv\b(?! ?\(curriculum)",
    "Object Detection": r"object[- ]detection|detection models?",
    "Image Segmentation": r"(image|instance|semantic)[- ]segmentation|segmentation",
    "YOLO": r"\byolo\w*",
    "OpenCV": r"open ?cv",
    "Image Processing": r"image[- ]processing",
    "Video Analytics": r"video[- ](analytics|inference|processing|understanding)|real[- ]time video",
    "OCR": r"\bocr\b",
    # deep learning / ML
    "PyTorch": r"py ?torch",
    "TensorFlow": r"tensor ?flow|\bkeras\b",
    "Deep Learning": r"deep[- ]learning|neural networks?|\bcnns?\b",
    "Machine Learning": r"machine[- ]learning|\bml\b",
    "Transformers": r"transformers?\b",
    "Hugging Face": r"hugging ?face",
    "scikit-learn": r"scikit|sklearn",
    "Model Training": r"model training|train(ing)? (ml |dl )?models|fine[- ]tun\w+",
    # generative AI
    "LLMs": r"\bllms?\b|large language models?",
    "Generative AI": r"gen ?ai\b|generative ai",
    "RAG": r"\brag\b|retrieval[- ]augmented",
    "LangChain": r"lang ?chain",
    "LangGraph": r"lang ?graph",
    "LlamaIndex": r"llama ?index",
    "Prompt Engineering": r"prompt[- ]engineering|prompting",
    "Agentic AI": r"agentic|ai agents?|multi[- ]agent|autonomous agents?",
    "Vector Databases": r"vector (db|database|store|search)s?|pgvector|faiss|pinecone|chroma ?db|milvus|qdrant|"
                        r"weaviate",
    "Embeddings": r"embeddings?|semantic search",
    "NLP": r"\bnlp\b|natural language processing",
    # serving / MLOps
    "FastAPI": r"fast ?api",
    "Docker": r"\bdocker\b|containeri[sz]",
    "Kubernetes": r"kubernetes|\bk8s\b",
    "MLflow": r"ml ?flow",
    "DVC": r"\bdvc\b",
    "MLOps": r"ml ?ops",
    "ONNX": r"\bonnx\b",
    "TensorRT": r"tensor ?rt",
    "Inference Optimization": r"inference optimi[sz]|model optimi[sz]|quantization|latency optimi[sz]",
    "AWS": r"\baws\b|amazon web services|sagemaker|\bec2\b",
    "Azure": r"\bazure\b",
    "GCP": r"\bgcp\b|google cloud|vertex ai",
    # general
    "Python": r"\bpython\b",
    "SQL": r"\bsql\b|postgres",
    "ETL Pipelines": r"\betl\b|data pipelines?|data ingestion",
}
_SKILL_RE = {k: re.compile(v, re.I) for k, v in SKILLS.items()}

# Skills that say little on their own (almost every AI job lists them): they count, but less.
GENERIC = {"Python", "SQL", "Machine Learning", "Docker", "AWS", "Azure", "GCP", "ETL Pipelines"}

# Title families -> the resume version names that suit them best (matched against the PDF file names).
FAMILIES = {
    "vision": (re.compile(r"computer vision|\bcv\b|vision|perception|image|video|imaging", re.I),
               ("computer", "vision", "cv")),
    "genai": (re.compile(r"gen ?ai|generative|\bllm|\brag\b|agentic|\bagents?\b|nlp|prompt|conversational", re.I),
              ("gen", "genai", "llm", "rag")),
    "ml": (re.compile(r"machine learning|\bml\b|mlops|deep learning|data scien|applied scien|\bai\b", re.I),
           ("machine", "learning", "ml")),
}

# Titles that are AI-adjacent but not the candidate's work (data analysts, BI, pure data engineering, SAP…).
OFF_TARGET_TITLE_RE = re.compile(
    r"\b(data analyst|business analyst|bi developer|power bi|tableau|sap|salesforce|servicenow|\.net|php|"
    r"wordpress|android|ios|flutter|frontend|front-end|ui/ux|qa|tester|test engineer|sdet|devops|sre|"
    r"network|embedded|firmware|hardware|vlsi|mechanical|civil|electrical|annotat\w*|labell?ing|"
    r"data entry|content writer|teacher|tutor|trainer|faculty|professor|research intern)\b", re.I)

# Large companies / MNCs: applications go through their portals; cold emails are not useful (the user's choice).
LARGE_COMPANY_NAMES = [
    # Indian IT services & large Indian groups
    "tcs", "tata consultancy", "tata elxsi", "tata technologies", "tata", "infosys", "wipro", "hcl", "hcltech",
    "tech mahindra", "ltimindtree", "lti mindtree", "larsen", "l&t", "ltts", "l&t technology", "mphasis",
    "persistent systems", "coforge", "zensar", "cyient", "hexaware", "birlasoft", "mastek", "kpit", "sonata software",
    "niit", "firstsource", "exl", "wns", "genpact", "reliance", "jio", "mahindra", "bajaj", "adani", "hdfc",
    "icici", "axis bank", "kotak", "sbi", "airtel", "bharti", "flipkart", "paytm", "zomato", "swiggy", "ola",
    "byju", "myntra", "nykaa", "phonepe", "lenskart", "freshworks", "zoho", "ust", "ust global", "mu sigma",
    "fractal", "tiger analytics", "latentview", "sasken", "happiest minds", "quess", "teamlease", "virtusa",
    "ness", "nagarro", "globallogic", "epam", "endava", "thoughtworks", "publicis sapient", "sapient",
    # global IT services / consulting
    "accenture", "cognizant", "capgemini", "ibm", "deloitte", "pwc", "pricewaterhousecoopers", "ey",
    "ernst & young", "ernst and young", "kpmg", "mckinsey", "bcg", "boston consulting", "bain", "atos", "dxc",
    "ntt data", "ntt", "fujitsu", "kyndryl", "unisys", "cgi", "conduent", "concentrix", "teleperformance",
    "optum", "unitedhealth", "gartner", "zs associates", "zs", "evalueserve",
    # big tech & large product companies
    "google", "alphabet", "microsoft", "amazon", "aws", "meta", "facebook", "apple", "netflix", "oracle",
    "salesforce", "adobe", "sap", "intel", "nvidia", "qualcomm", "amd", "samsung", "sony", "lg", "cisco",
    "dell", "hp", "hewlett packard", "hpe", "vmware", "broadcom", "siemens", "bosch", "philips", "ge",
    "ge vernova", "ge healthcare", "honeywell", "abb", "schneider", "hitachi", "hitachi energy", "panasonic",
    "toshiba", "ericsson", "nokia", "uber", "walmart", "target", "paypal", "visa", "mastercard", "american express",
    "jpmorgan", "jp morgan", "j p morgan", "jpmorganchase", "jpmorgan chase", "jp morgan chase", "chase", "goldman sachs", "morgan stanley", "citi", "citibank", "barclays", "hsbc",
    "deutsche bank", "wells fargo", "bank of america", "ubs", "standard chartered", "fidelity", "blackrock",
    "wsp", "aecom", "jacobs", "cummins", "caterpillar", "cnh", "john deere", "shell", "bp", "unilever", "hindustan unilever", "nestle",
    "pepsico", "coca-cola", "procter", "p&g", "akzonobel", "astrazeneca", "novartis", "pfizer", "gsk",
    "thomson reuters", "elsevier", "relx", "experian", "equifax", "nielsen", "intuit", "servicenow",
    "workday", "atlassian", "linkedin", "booking", "expedia", "airbnb", "spotify", "x", "twitter",
]
_SUFFIX_RE = re.compile(r"\b(private|pvt|limited|ltd|llp|inc|incorporated|corp|corporation|co|company|plc|gmbh|"
                        r"technologies|technology|tech|solutions|services|systems|software|consulting|global|"
                        r"group|india|international)\b\.?", re.I)


def _company_key(name: str) -> str:
    n = re.sub(r"[^a-z0-9& ]+", " ", (name or "").lower())
    n = _SUFFIX_RE.sub(" ", n)
    return re.sub(r"\s+", " ", n).strip()


_LARGE = {_company_key(n) for n in LARGE_COMPANY_NAMES} - {""}


def is_large_company(name: str) -> bool:
    """Known large company / MNC (Infosys, LTIMindtree, Accenture, Google…)? Exact name match after removing
    suffixes such as 'Limited' or 'Technologies', so 'Infosys Limited' matches but 'Infosys-like AI' does not."""
    key = _company_key(name)
    if not key:
        return False
    if key in _LARGE:
        return True
    words = key.split()
    # "Accenture Strategy", "Deloitte USI", "Capgemini Engineering": a large-company name followed by a unit name
    return len(words) >= 2 and (words[0] in _LARGE or " ".join(words[:2]) in _LARGE) and len(words[0]) >= 3


def skills_in(text: str) -> list[str]:
    """Canonical skills mentioned in a text, in the SKILLS order."""
    t = text or ""
    return [k for k, rx in _SKILL_RE.items() if rx.search(t)]


def family_of(title: str) -> str | None:
    for name, (rx, _) in FAMILIES.items():
        if rx.search(title or ""):
            return name
    return None


@dataclass
class KeywordMatch:
    score: int
    matching: list[str]
    missing: list[str]
    family: str | None
    reasons: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        return "; ".join(self.reasons)


def keyword_match(title: str, text: str, resume_skills: set[str]) -> KeywordMatch:
    """Score 0-100 from the title family and the overlap between the job's skills and the resume's skills.

    Short texts (a search snippet only, e.g. LinkedIn) are judged mostly on the title; full job descriptions need
    real skill overlap."""
    job_sk = skills_in(f"{title}\n{text}")
    matching = [k for k in job_sk if k in resume_skills]
    missing = [k for k in job_sk if k not in resume_skills]
    fam = family_of(title)
    reasons = []
    score = 0
    if RELEVANT_TITLE_RE.search(title or ""):
        score += 35
        reasons.append(f"AI/ML title ({fam or 'ai'})")
    if OFF_TARGET_TITLE_RE.search(title or ""):
        score -= 40
        reasons.append("off-target title")
    specific = [k for k in matching if k not in GENERIC]
    score += min(45, 9 * len(specific)) + min(10, 3 * (len(matching) - len(specific)))
    full_jd = len(text or "") >= 600
    if full_jd:
        if len(job_sk) >= 3:
            share = len(matching) / len(job_sk)
            score += round(10 * share)
            if share < 0.35:
                score -= 15
                reasons.append(f"only {len(matching)}/{len(job_sk)} of the job's skills are in the resume")
        if not specific:
            score -= 20
            reasons.append("full description mentions none of your specific AI skills")
    else:
        score += 10                         # snippet only: no evidence against, judged on the title
        reasons.append("short description (snippet only)")
    if specific:
        reasons.append("skills: " + ", ".join(specific[:6]))
    return KeywordMatch(max(0, min(100, score)), matching, missing, fam, reasons)


def best_variant(variant_texts: dict[str, str], title: str, text: str) -> str:
    """Resume version for this job: the title family first (file name), then skill overlap."""
    fam = family_of(title)
    job_sk = set(skills_in(f"{title}\n{text}"))

    def name_hit(key: str) -> int:
        if not fam:
            return 0
        stem = re.sub(r"[^a-z]+", " ", key.lower())
        return int(any(w in stem.split() or stem.startswith(w) for w in FAMILIES[fam][1]))

    def overlap(key: str) -> int:
        return len(job_sk & set(skills_in(variant_texts[key])))

    return max(variant_texts, key=lambda k: (name_hit(k), overlap(k)))


def pretty_list(items: list[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]
