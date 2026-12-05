from email import message_from_bytes, policy
from pathlib import Path

import pytest

from job_agent.gmail_client import build_message


def test_message_has_body_and_pdf_attachment(tmp_path):
    RESUME = tmp_path / "AI_ML.pdf"            # a stand-in file: real resumes are never part of the repo
    RESUME.write_bytes(b"%PDF-1.4\n% test\n%%EOF\n")
    m = build_message("me@x.com", "hr@acme.com", "ML Engineer – Name", "Hello\nBody", RESUME, "AI_ML.pdf")
    parsed = message_from_bytes(m.as_bytes(), policy=policy.default)
    assert parsed["To"] == "hr@acme.com" and parsed["Subject"] == "ML Engineer – Name"
    parts = list(parsed.walk())
    att = [p for p in parts if p.get_filename() == "AI_ML.pdf"]
    assert att and att[0].get_content_type() == "application/pdf"
    assert att[0].get_payload(decode=True) == RESUME.read_bytes()


def test_missing_attachment_raises():
    with pytest.raises(FileNotFoundError):
        build_message(None, "a@b.com", "s", "b", Path("/nonexistent.pdf"))
