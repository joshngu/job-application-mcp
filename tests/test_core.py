"""Offline tests for parsing, skill extraction, ranking and answer matching."""

from pathlib import Path

import pytest

from job_mcp import apply, db, matching
from job_mcp.resume import extract_text, parse_resume
from job_mcp.text import extract_skills, strip_html

FIXTURE = Path(__file__).parent / "fixtures" / "sample_resume.txt"


@pytest.fixture(autouse=True)
def tmp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_MCP_HOME", str(tmp_path))


def test_parse_resume():
    p = parse_resume(extract_text(FIXTURE))
    assert p["name"] == "Jordan Rivera"
    assert (p["first_name"], p["last_name"]) == ("Jordan", "Rivera")
    assert p["email"] == "jordan.rivera@example.com"
    assert "linkedin.com/in/jordanrivera" in p["linkedin"]
    assert {"python", "go", "kubernetes", "kafka"} <= set(p["skills"])
    assert p["years_experience"] >= 5
    assert "Senior Software Engineer" in p["past_titles"]


def test_skill_extraction_avoids_english_false_positives():
    assert "go" not in extract_skills("Ready to go to market and go fast.")
    assert {"go", "python", "c++", "c#", "node.js"} <= set(
        extract_skills("Python, Go, C++, C# and node.js"))
    assert "java" not in extract_skills("JavaScript only")
    assert "excel" not in extract_skills("excellent communication")


def test_strip_html_double_encoded():
    assert strip_html("&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;") == "Hello & welcome"


def _job(i, title, desc, location="New York, NY", remote=False):
    return {"id": f"t:{i}", "source": "greenhouse", "company": "acme", "title": title,
            "location": location, "remote": remote, "url": None, "apply_url": None,
            "description": desc, "posted_at": None}


def test_rank_orders_relevant_jobs_first():
    profile = parse_resume(extract_text(FIXTURE))
    profile["resume_text"] = extract_text(FIXTURE)
    profile["desired_titles"] = ["Backend Engineer"]
    profile["desired_locations"] = ["new york"]
    jobs = [
        _job(1, "Account Executive", "Sell our product. Quota, sales pipeline, CRM."),
        _job(2, "Backend Engineer", "Python, Go, Kafka, Kubernetes, PostgreSQL, AWS microservices."),
        _job(3, "Software Engineering Intern", "Python internship for students."),
        _job(4, "Backend Engineer", "Python, Kafka, AWS.", location="London, UK"),
    ]
    db.upsert_jobs(jobs)
    ranked = matching.rank(db.active_jobs(), profile)
    assert ranked[0]["job_id"] == "t:2"
    assert ranked[-1]["job_id"] == "t:1"
    order = [r["job_id"] for r in ranked]
    assert order.index("t:2") < order.index("t:4")  # location preference
    intern = next(r for r in ranked if r["job_id"] == "t:3")
    assert intern["why"]["seniority_note"]

    strict = matching.rank(db.active_jobs(), profile, location_strict=True)
    assert "t:4" not in [r["job_id"] for r in strict]


def test_exclude_keywords():
    profile = {"skills": [], "exclude_keywords": ["intern"], "resume_text": "python"}
    jobs = [_job(1, "Software Engineering Intern", "x"), _job(2, "Engineer", "python")]
    assert [r["job_id"] for r in matching.rank(jobs, profile)] == ["t:2"]


def test_answer_matching_direction():
    answers = {"Please select the country where you currently reside.": "US", "School": "MIT"}
    country = {"key": "1", "label": "Country*"}
    reside = {"key": "2", "label": "Please select the country where you currently reside. *"}
    school = {"key": "3", "label": "School*"}
    assert apply._match_answer(country, answers) is None
    assert apply._match_answer(reside, answers) == "US"
    assert apply._match_answer(school, answers) == "MIT"


def test_pick_option_aliases():
    assert apply._pick_option(["UK", "US", "Canada"], "United States") == "US"
    assert apply._pick_option(["Yes", "No"], "no") == "No"
    assert apply._pick_option(["Option A"], "zzz") is None


def test_standard_field_mapping():
    profile = {"name": "Jordan Rivera", "email": "j@x.com", "resume_path": "/r.pdf"}
    std = lambda label, kind="text": apply._standard_value({"label": label, "kind": kind}, profile)[0]
    assert std("Full name ✱") == "name"
    assert std("Name Pronunciation | How do you pronounce your name?") is None
    assert std("Email*") == "email"
    assert std("Resume/CV", "file") == "resume_path"
    assert std("Autofill from resume", "file") == "skip_autofill_upload"


def test_application_tracking():
    db.upsert_jobs([_job(1, "Engineer", "python")])
    db.upsert_application("t:1", "filled", cover_letter="hi")
    db.upsert_application("t:1", "submitted")
    a = db.get_application("t:1")
    assert a["status"] == "submitted" and a["cover_letter"] == "hi"
    with pytest.raises(ValueError):
        db.upsert_application("t:1", "bogus")
